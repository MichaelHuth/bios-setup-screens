"""
Run BIOS setup code in a real-mode x86 emulator (Unicorn) to capture the text screens it draws.

The harness provides 16 MB of memory (ram_mb) with the ROM at the top of the first MB and of the
4 GB space, a BIOS data area for 80x25 color text mode, INT 10h video services writing into text
memory at B8000 (fonts, palette, blinking and 350-line mode included), a CMOS RAM, a refresh bit
on port 61h (delay loops), PIT channel 2 (CPU speed measurement), the 8042 keyboard controller
(self-tests, command byte, A20 gate, AMI extensions, a PS/2 mouse), port 92h, Intel PAM shadow
RAM for C0000-FFFFF once PCI configuration space is used, and the PIC's IRQ 1 mask.
Interrupts the ROM handles itself (INT 13h, 14h, 15h, 17h once POST installed them) go to its
own handlers, so a whole POST can run.

Keys come either from a list given to INT 16h (setup code run directly), or with press_keys()
as scan codes typed on the keyboard: put in the 8042, raised as IRQ 1 and handled by the ROM's
own INT 09h/16h (e.g. DEL during POST, then navigating a setup). When the code waits for a key
and no keys are left, emulation stops and the screen is complete; snapshot()/restore() and
resume() continue from such a point with other keys.
"""

from __future__ import annotations

import collections
import contextvars
import copy
import ctypes
import functools
import re
import struct
import threading
from collections.abc import Callable, Iterable, Sequence
from typing import Any, NamedTuple, Protocol

import capstone
from PIL import Image
from unicorn import x86_const

from unicorn import (
    Uc,
    UcError,
    UC_ARCH_X86,
    UC_MODE_16,
    UC_HOOK_BLOCK,
    UC_HOOK_CODE,
    UC_HOOK_INTR,
    UC_HOOK_INSN_INVALID,
    UC_HOOK_INSN,
    UC_HOOK_MEM_READ,
    UC_HOOK_MEM_UNMAPPED,
    UC_HOOK_MEM_WRITE,
    UC_HOOK_MEM_WRITE_PROT,
    UC_MEM_FETCH_UNMAPPED,
    UC_PROT_ALL,
    UC_PROT_EXEC,
    UC_PROT_READ,
)
from unicorn.x86_const import (
    UC_X86_INS_CPUID,
    UC_X86_INS_IN,
    UC_X86_INS_OUT,
    UC_X86_REG_AH,
    UC_X86_REG_AL,
    UC_X86_REG_AX,
    UC_X86_REG_BH,
    UC_X86_REG_BL,
    UC_X86_REG_BP,
    UC_X86_REG_BX,
    UC_X86_REG_CH,
    UC_X86_REG_CL,
    UC_X86_REG_CR0,
    UC_X86_REG_CS,
    UC_X86_REG_CX,
    UC_X86_REG_DH,
    UC_X86_REG_DL,
    UC_X86_REG_DI,
    UC_X86_REG_DS,
    UC_X86_REG_DX,
    UC_X86_REG_EFLAGS,
    UC_X86_REG_EIP,
    UC_X86_REG_ES,
    UC_X86_REG_GDTR,
    UC_X86_REG_IDTR,
    UC_X86_REG_IP,
    UC_X86_REG_SI,
    UC_X86_REG_SP,
    UC_X86_REG_SS,
    UC_X86_REG_EAX,
    UC_X86_REG_EBX,
    UC_X86_REG_ECX,
    UC_X86_REG_EDX,
    UC_X86_REG_ESP,
    UC_X86_REG_EBP,
    UC_X86_REG_ESI,
    UC_X86_REG_EDI,
)

import ich_usb
import megaplex
import necserver
import rdram
import siemens
import smsc
from textscreen import FONTS, Screen

VRAM = 0xB8000
MDA_VRAM = 0xB0000  # (the text page in mode 7)
PAGE_SIZE = 0x1000  # of a text page of 80x25
PAGED_CALLS = (0x02, 0x03, 0x08, 0x09, 0x0A, 0x13)  # INT 10h functions with a page in BH
# the ROM fonts as a VGA BIOS would have them (INT 10h AX=1130h): character height -> address
FONT_ADDRS = {16: 0xC1000, 14: 0xC2000, 8: 0xC3000}
FONT_PLANE = 0xA0000  # fonts loaded into plane 2: 32 bytes per character
FONT_BLOCKS = [0, 0x4000, 0x8000, 0xC000, 0x2000, 0x6000, 0xA000, 0xE000]  # its 8 fonts
SHADOW_BASE = 0xC0000
CR0_CD, MTRR_WRITE_BACK = 0x40000000, 6  # (cache_as_ram)
ALI_P54C = b"PCI/ISA P54C BIOS"  # (Acer: see _ali_pam)
TIMER_SLICE = 500_000  # instructions between two timer interrupts (with timer_irq)
_REGISTER = re.compile(r"\be?([abcd])[xlh]\b")  # AL, AH, AX and EAX are one: "a"
# without timer_irq: slices spent in one loop that only an interrupt can end (_tick_wait) before
# it gets timer ticks, and the instructions between two of them then
TICK_WAIT_SLICES, TICK_WAIT_SLICE = 3, 20_000
# with a VL82C480, every so many reads of port 61h the refresh bit has not changed: here it
# changes with each read and not with time, and Quadtel's loop for this chipset, which reads it
# twice per round and waits for a low first read, would stay in step with it for ever. (Not for
# all: a POST that times its CPU with the bit measures another clock then)
REFRESH_SLIP = 1021
# refresh toggles (port 61h bit 4, one per 15 us) in one 55 ms timer tick: a POST counting them
# between two timer interrupts expects about 1820 cycles (Award 286: "REFRESH TIMING ERROR")
REFRESH_PER_TICK = 3640
PIT_TICKS_PER_REFRESH = 0x10000 / REFRESH_PER_TICK
REFRESH_PER_RTC_CYCLE = REFRESH_PER_TICK / 54.925 / 32.768  # and in one of the RTC's crystal
# ports written only for an I/O delay (no device here): Gigabyte's KT133 boards write E0h 4096
# times per bit of a GPIO handshake, others EBh/EDh
DELAY_PORTS = frozenset((0xE0, 0xEB, 0xED))
CMOS_POLLS = 2_000_000  # reads of one CMOS register in a row that stop a run (cmos_polls)
BEEPS = 200  # beeps that stop a run: POST beeping its error for ever (AMI's error-beep loop)
# "mov ebx,8000C854h" with a return address in SP: the 450KX's bridge at 0:19h, before there is RAM
ORION_BOOT = bytes.fromhex("66bb54c80000bc")
TRENT_MARK = b"@(#)Apricot VT/GTB+ BIOS"  # Apricot's Trent (IBM's SurePath core)
ICL_MARK = b"OKICL1"  # the start of Fujitsu ICL's own BIOS (ErgoPro)
# "in al,61h" twice in a row: both reads fall into one 15 us refresh period (ICL ErgoPro e452:
# with a toggle on each, the loop testing the second read never saw the bit set)
PORT61_PAIR = bytes.fromhex("e461e461")
# ICL's wait for a device: 66 refresh pulses a millisecond, and between two of them the device
# asked over a dozen ports: behind "in al,61h" and al,10h / cmp al,dh / je / mov dh,al / loop
ICL_WAIT = re.compile(rb"\xe4\x61\x24\x10(?:\x3a\xc6|\x38\xf0)\x74\xf2\x8a\xf0\xe2\xee")
ICL_WAIT_STEP = 256  # pulses one pass counts as
BEEP_READS = 1000  # port 61h reads (about 15 ms of refresh toggles) a beep lasts at least
# an XT's switch block 1 as its 8255 reads it: bit 0 POST loop off, 2-3 all memory banks,
# 4-5 CGA 80 columns (10b), 6-7 one floppy drive
XT_SWITCHES = 0x2C
M7101_IDLE = 0x04  # the ALi M7101 SMBus host's status: idle (_m7101_write)
MAX_SECONDS = 90  # wall-clock time of one run at most (a POST that loops through slow code)
# bytes after a shadow RAM switch that the CPU still runs as it fetched them before (the 486's
# prefetch queue): UMC BIOSes switch F0000 to the ROM from code there, read a word from the
# ROM and switch back
PREFETCH = 16
# Intel chipsets a BIOS may look for on the PCI bus: device ID -> (device, function, class
# code); the vendor is 8086h. A ROM's chipset is recognised by these IDs in its code.
INTEL_PCI = {
    0x1237: (0, 0, 0x060000),  # 440FX host bridge
    0x7030: (0, 0, 0x060000),  # 430VX host bridge
    0x7100: (0, 0, 0x060000),  # 430TX host bridge
    0x7190: (0, 0, 0x060000),  # 440BX host bridge
    0x7192: (0, 0, 0x060000),  # 440BX host bridge (no AGP)
    0x7120: (0, 0, 0x060000),  # 810 host bridge
    0x7122: (0, 0, 0x060000),  # 810-DC100 host bridge
    0x7124: (0, 0, 0x060000),  # 810E host bridge
    0x122D: (0, 0, 0x060000),  # 430FX host bridge
    0x1250: (0, 0, 0x060000),  # 430HX host bridge
    0x04A3: (0, 0, 0x060000),  # 430LX/NX host bridge (82434LX/NX PCMC, mechanism #2)
    0x0484: (2, 0, 0x060100),  # 82378 SIO ISA bridge beside it (device 2 there)
    0x0482: (2, 0, 0x060200),  # 82375 PCEB EISA bridge (EISA boards instead of the SIO)
    0x7000: (7, 0, 0x060100),  # PIIX3 ISA bridge
    0x7010: (7, 1, 0x010180),  # PIIX3 IDE
    0x7110: (7, 0, 0x060100),  # PIIX4 ISA bridge
    0x7111: (7, 1, 0x010180),  # PIIX4 IDE
    0x122E: (7, 0, 0x060100),  # PIIX ISA bridge
    0x2410: (31, 0, 0x060100),  # ICH LPC bridge
    0x2420: (31, 0, 0x060100),  # ICH0 LPC bridge
    0x2570: (0, 0, 0x060000),  # 865PE/G host bridge
    0x2578: (0, 0, 0x060000),  # 875P host bridge
    0x24D0: (31, 0, 0x060100),  # ICH5 LPC bridge
    0x2560: (0, 0, 0x060000),  # 845G/GE/PE host bridge
    0x1A30: (0, 0, 0x060000),  # 845 host bridge (82845 MCH, with the ICH2)
    0x2500: (0, 0, 0x060000),  # 820 host bridge (82820 MCH: RDRAM, with the ICH)
    0x2530: (0, 0, 0x060000),  # 850 host bridge (82850 MCH: RDRAM, with the ICH2)
    0x2440: (31, 0, 0x060100),  # ICH2 LPC bridge
    0x24C0: (31, 0, 0x060100),  # ICH4 LPC bridge
}
# for messages about boards whose POST cannot run here
EMULATED = (
    "only Intel chipsets are: 430FX/HX/VX/TX, 440FX/BX, 810, 845, 865 and 875 with "
    "PIIX or ICH south bridges, the SiS 5501, 5511, 5597 and 85C496, the ALi M1217, M1489, "
    "M6117 and Aladdin IV, V and Pro II, the UMC 8881/8886, the STPC Client, and VIA "
    "chipsets with a VT82C586/596/686 or VT8231/8233/8235/8237 south bridge, loosely)"
)
# hosts whose PAM registers are at 90h-96h (865/875 and later) instead of 59h-5Fh
PAM_AT_90 = {0x1A30, 0x2560, 0x2570, 0x2578, 0x2770, 0x2778, 0x29A0}
# hosts with DRAM row boundaries at 60h-67h (row 0 at 60h) that AMI sizes row by row from
# address 0: 430FX, HX, VX, TX (4 MB units), 440FX, 440BX (8 MB units) -> the units' shift
ROW_SIZED_HOSTS = {0x122D: 22, 0x1237: 23, 0x1250: 22, 0x7030: 22, 0x7100: 22, 0x7190: 23}
# hosts whose PAM registers have a cache enable bit (2 and 6) beside read and write enable:
# 430LX/NX, FX, HX, VX, TX (82439HX datasheet, 3.2.17); reserved bits on the others
PAM_CACHE_HOSTS = {0x0483, 0x04A3, 0x122D, 0x1250, 0x7030, 0x7100}
# boards whose BIOS only shows anything once it has found a VGA card on the PCI bus (and run
# its expansion ROM): a plain one is put on bus 0 (QEMU's standard VGA IDs)
VGA_CARD_HOSTS = {0x1130, 0x1A30, 0x2530, 0x2560, 0x2570, 0x2578, 0x2770, 0x2778, 0x29A0}
VGA_CARD = (2, 0, 0x1234, 0x1111)
DDR_HOSTS = {0x2560, 0x2570, 0x2578}
# read-only strap bits: device ID -> {register: (mask, value)} (845G/GE/PE: DRC bits 1-0 tell
# the DRAM type the board was built for, 01 = DDR)
STRAPS = {
    0x2560: {0x7C: (0x03, 0x01)},
    0x3057: {0x42: (0x50, 0x50)},  # (VT82C686 power management: 42h bits 4 and 6, which
    # POST waits for after setting up the ISA function, read 1; bit 6: TriGem Santa Fe's boot block)
    # (ICH2 and ICH4 GEN_PMCON_1 bit 9, PWRBTN_LVL: the power button is not pressed, which FSC
    # D1372's POST and nr120102's boot block wait for)
    **dict.fromkeys((0x2440, 0x24C0), {0xA1: (0x02, 0x02)}),
    0x8409: {0x82: (0x40, 0x40)},  # (VX855 bus control 82h bit 6: Wyse Cx0's boot block)
    # (ServerWorks CNB20LE 90h low nibble: the boot block of der4231 wants it non-zero after
    # its table wrote it 0 with mask F0h, a read-only status there)
    0x0009: {0x90: (0x0F, 0x01)},
    0x4409: {0xE8: (0xFF, 0x40)},
    # (KM400, also sold as KM266 Pro, F6h, the chip's revision: k7vm3's boot block halts with
    # code A0h below 80h)
    0x3205: {0xF6: (0xFF, 0x80)},
}  # (VX855 D0F4 E8h: Wyse Cx0's TrustedCore sets up its
# memory pool only above 30h; meaning unknown)
# bits that start an action and read 0 once it is done (845: 57h bit 1 starts the buffer
# strength calibration)
# Intel host bridges' SMRAM control register (bit 6 D_OPEN: A0000-BFFFF is RAM for code outside
# SMM, which is how POST copies the SMM handler there): host ID -> register
SMRAM_REGS = {
    **dict.fromkeys((0x1A30, 0x2500, 0x2530, 0x2560, 0x2570, 0x2578, 0x3340, 0x3580), 0x9D),
    0x2770: 0x9D,  # (945G)
    0x29A0: 0x9D,  # (P965)
    0x2778: 0x9D,  # (3000)
    **dict.fromkeys((0x7180, 0x7190, 0x7192, 0x7120, 0x7122, 0x7124), 0x72),
}
# the 810's and 815's own SMRAM control at 70h (bits 3-2; s58mf2s1's POST writes C4h there to
# copy its SMM code, and 72h is something else on the 815)
I810_HOSTS = (0x7120, 0x7122, 0x7124, 0x1130)
PC133_HOSTS = (0x1A30,)  # SDRAM boards whose DIMMs must be PC133 (845)
SELF_CLEARING = {
    # (ServerWorks GC-LE and GC-SL: DDR training engine; DRAM initialised)
    **dict.fromkeys((0x0014, 0x0017), {0x74: 0x0C, 0x93: 0x40}),
    0x2560: {0x57: 0x02},
    0x7006: {0x5A: 0x80},
    0x0691: {0x5A: 0x80},
    0x1A30: {0x96: 0x80},  # (94h bit 23 starts a command, GA-8TM polls it)
    0x2500: {0x96: 0x80},
    0x2530: {0x96: 0x80, 0x88: 0x20},  # (RICM, see rdram; RDPS POOLINIT)
    **dict.fromkeys((0x7120, 0x7122, 0x7124), {0x96: 0x80}),  # (the 810's too: _pci_write)
    0x84C5: dict.fromkeys((0xC2, 0xC3, 0xC6, 0xC7), 0xFF),  # (450GX: errors, cleared by a 1)
    0x84C4: dict.fromkeys((0x71, 0xC4, 0xC5, 0xC6, 0xC7), 0xFF),
    0x0009: {0x7B: 0x08},  # (ServerWorks CNB20LE: polled after writing 01h/0Ah, der4231)
    0x0008: {0x7B: 0x08},  # (and the CNB20HE after 1Ah, PowerEdge 2500)
}  # (AMD-751: 5Ah bit 7 starts
# the SDRAM mode register set)
# revision IDs of the steppings that were sold (some BIOSes stop on earlier ones; else 1)
REVISIONS = {0x2570: 2, 0x2578: 2}
# Hardware monitor at ports 295h/296h: the voltage inputs 20h-24h (16 mV a step) are the same
# on Winbond and ITE chips: Vcore 1.6 V, 2.5 V, 3.3 V, 5 V (behind a 1.68 divider) and 12 V
# (3.8-4.1); all ones showed as 4.08 V, 16.32 V ... on the hardware monitor pages
HWMON_VOLTAGES = {0x20: 0x64, 0x21: 0x9C, 0x22: 0xCE, 0x23: 0xBA, 0x24: 0xBB}
# their SMBus address (both makers' register 48h, power-on value 2Dh): MSI MS-6339's POST takes
# FFh there for a missing monitor and hides its setup page
HWMON_VOLTAGES[0x48] = 0x2D
# ITE IT87xx (taken unless the BIOS chooses a Winbond-only register): -12 V at 25h (the scale
# of AMI's Hi-Flex
# setup) or 26h (AMIBIOS 7's), 5 V standby at 27h, the battery at 28h, temperatures in degrees
# at 29h-2Bh. Winbond has a temperature at 27h and fan counts at 28h-2Ah instead.
HWMON_ITE = {0x25: 0x3D, 0x26: 0xEE, 0x27: 0xBA, 0x28: 0xBC, 0x29: 0x26, 0x2A: 0x20, 0x2B: 0x2D}
# their status registers 01h-03h: no alarm (case closed); 0Ah: the processor's VID pins, 1.60 V
# (VRM 8.4; all ones is no processor: Gigabyte 6CMC7 showed characters for its "CPU VID")
HWMON_ITE |= {0x01: 0x00, 0x02: 0x00, 0x03: 0x00, 0x0A: 0x09}
# Fans turning (CPU, system, third): their counts (ITE 0Dh-0Fh, Winbond 28h-2Ah) are
# 1,350,000 / (RPM x divisor), with the divisors the BIOS set (ITE 0Bh; Winbond 47h, 4Bh and
# 5Dh, kept with their power-on values); all ones read as stopped fans (0 RPM)
FAN_RPM = (4500, 3000, 2700)
# The layout is chosen by the first register the BIOS selects that only one of the two has
# (MSI's 952 series initialises both: ITE's fan registers first, Winbond's bank select later),
# or by a value only Winbond's (and the LM78's) configuration register 40h is given: 00h
# (stopped) or 80h (initialise; ITE's 40h is a temperature limit). PCChips 598, 2k0308s:
# 40h = 00h, 01h, then the fan at 29h; 01h alone also comes from ITE boards (PCChips M586LMR)
HWMON_ITE_ONLY = frozenset((0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x13, 0x14, 0x15, 0x16, 0x17))
HWMON_WINBOND_ONLY = frozenset((0x47, 0x4E, 0x4F))
HWMON_WINBOND_CONFIG = (0x00, 0x80)
# (Winbond: its temperature at 27h, 38 C; the VID pins, 1.60 V, in 47h bits 0-3 and 49h bit 0;
# the alarms at 41h and 42h; -12 V and -5 V at 25h and 26h, as the W83782D and W83627HF scale
# them; in bank 5 the 5 V standby and the battery, 3.0 V)
HWMON_WINBOND = {0x25: 0x23, 0x26: 0x36, 0x27: 0x26, 0x41: 0x00, 0x42: 0x00, 0x49: 0x02}
HWMON_WINBOND_BANK5 = {0x50: 0xCE, 0x51: 0xBC}
HWMON_DIVISORS = {0x0B: 0x09, 0x47: 0x59, 0x4B: 0x44, 0x5D: 0x00}
# VT82C686A's own hardware monitor (function 4: I/O base at 70h, decoded with 74h bit 0), in
# the scales of the Linux via686a driver: temperatures 38, 32 and 45 C at 20h, 21h and 1Fh (the
# chip's curve), Vcore 1.6 V, 2.5 V, 3.3 V, 5 V and 12 V at 22h-26h, fan counts at 29h/2Ah
# (the CPU and system fans of FAN_RPM, with the divisors of 47h bits 4-5 and 6-7)
VIA_HWMON = {0x1F: 0xAE, 0x20: 0xA0, 0x21: 0x93, 0x22: 0x82, 0x23: 0xCD, 0x24: 0xCB}
VIA_HWMON |= {0x25: 0xC5, 0x26: 0xC3, 0x47: 0x5F}
# Genesys GL520SM at SMBus 2Dh (PCChips' VIA boards), in the scales of the Linux gl520sm
# driver: chip ID 20h, temperatures 38 and 32 C at 04h and 0Eh (value - 130), Vcore 1.6 V at
# 0Dh and 3.3 V at 14h (19 mV steps), 12 V at 13h (through the board's divider), 5 V at 15h
# (23.75 mV steps); the fan counts of FAN_RPM in the word at 07h (fan 1 first), with the
# divisors of 0Fh bits 6-7 and 4-5 (480000 / (count * divisor) RPM)
GL520_ADDRESS = 0x2D
# a Winbond monitor on the SMBus (Intel 845 boards' AMI Hi-Flex: nr120102 at 2Ch), from 20h on
# answered as the one at 295h in Winbond's layout (_smbus_winbond)
WINBOND_ADDRESSES = (0x2C, 0x2D)
GL520 = {0x00: 0x20, 0x04: 0xA8, 0x0D: 0x54, 0x0E: 0xA2, 0x13: 0x98, 0x14: 0xAE, 0x15: 0xD2}
# the other functions of an ICH south bridge and the devices beside it on bus 0
ICH_FUNCTIONS = {
    0x2440: {
        (31, 1): (0x244B, 0x010180),
        (31, 3): (0x2443, 0x0C0500),
        (31, 5): (0x2445, 0x040100),
        (30, 0): (0x244E, 0x060400),
        (1, 0): (0x1A31, 0x060400),
    },
    0x2410: {
        (31, 1): (0x2411, 0x010180),
        (31, 3): (0x2413, 0x0C0500),
        (31, 5): (0x2415, 0x040100),
        (30, 0): (0x2418, 0x060400),
        (1, 0): (0x7121, 0x030000),
    },
    0x24C0: {
        (31, 1): (0x24CB, 0x010180),
        (31, 3): (0x24C3, 0x0C0500),
        (31, 5): (0x24C5, 0x040100),
        (30, 0): (0x244E, 0x060400),
        (1, 0): (0x2561, 0x060400),
    },
    0x24D0: {
        (31, 1): (0x24DB, 0x010180),
        (31, 3): (0x24D3, 0x0C0500),
        (31, 5): (0x24D5, 0x040100),
        (30, 0): (0x244E, 0x060400),
        (1, 0): (0x2571, 0x060400),
    },
    0x2420: {
        (31, 1): (0x2421, 0x010180),
        (31, 3): (0x2423, 0x0C0500),
        (31, 5): (0x2425, 0x040100),
        (30, 0): (0x2428, 0x060400),
        (1, 0): (0x7123, 0x030000),
    },
}
# (VIA: 17.0, 7.4; a PIIX4's: 7.3, 2.3)
SMBUS_FUNCTIONS = {(31, 3): 0x20, (7, 3): 0x90, (2, 3): 0x90, (17, 0): 0xD0, (7, 4): 0x90}
# VIA chipsets, modelled loosely: their host bridge (an ID from the ROM), the AGP bridge at
# device 1 and the south bridge with its IDE function; no shadow RAM registers (C0000-FFFFF
# stay plain RAM, which is what a BIOS sees once it has copied itself there). South bridges:
# ID -> device on bus 0 (VT8233 and later at 17, VT82C586/596/686 at 7)
VIA_SOUTH = {
    0x3074: 17,
    0x3147: 17,
    0x3177: 17,
    0x3227: 17,
    0x3109: 17,
    0x8231: 17,
    0x3372: 17,
    0x3337: 17,
    0x8324: 17,
    0x8409: 17,
    0x0686: 7,
    0x0596: 7,
    0x0586: 7,
}
# VIA's single-chip-like north bridges, by south bridge: the host bridge's base device ID
VIA_SOC_HOSTS = {0x8409: 0x0409, 0x8324: 0x0324}
# "mov ecx, C0010010h" (the K7's SYSCFG): an Athlon BIOS, which shadows C0000-FFFFF through
# the CPU's fixed-range MTRRs (RdDram/WrDram, bits 4 and 3 of each 4 KB range's type byte in
# MSRs 268h-26Fh) rather than the chipset's registers
K7_SYSCFG = bytes.fromhex("66b9100001c0")
# AMD Athlon north bridges (host ID -> its AGP bridge's ID) found beside VIA south bridges
AMD_HOSTS = {0x7006: 0x7007, 0x700E: 0x700F}
# the AMD-756's ISA, IDE and power management functions: its boards' AMD-751 host is addressed
# by number (Gigabyte GA-7IXE; the south bridge modelled as a VIA 686, enough for POST)
AMD756 = (0x7408, 0x7409, 0x740B)
# ICH to ICH5 LPC bridges, whose GPIO block is at the base in 58h (_ich_gpio_base)
ICH_GPIO_LPC = (0x2410, 0x2420, 0x2440, 0x244C, 0x2480, 0x248C, 0x24C0, 0x24CC, 0x24D0, 0x24DC)
VIA_HOSTS = (
    0x0691,
    0x0693,
    0x0305,
    0x0391,
    0x0597,
    0x0598,
    0x0501,
    0x0585,
    0x0595,
    0x0601,
    0x0605,
    0x3099,
    0x3101,
    0x3102,
    0x3112,
    0x3116,
    0x3123,
    0x3128,
    0x3148,
    0x3156,
    0x3168,
    0x3188,
    0x3189,
    0x3205,
    0x3208,
    0x3213,
    0x3258,
    0x3259,
    0x0204,
    0x0259,
    0x0269,
    0x0282,
    0x0296,
    0x0314,
    0x0364,
)
# Base address registers of the emulated devices: device ID -> {register: size mask | type bits}
# (I/O: bit 0; memory: bit 3 prefetchable). Sizing writes FFFFFFFFh and reads the mask back;
# BARs not listed are not implemented and read 0.
_IO16, _IO8 = 0xFFFFFFF1, 0xFFFFFFF9
PCI_BARS = {
    0x7101: {0x10: 0xFFFFFFC1, 0x14: 0xFFFFFFE1},  # (ALi M7101: ACPI 64 ports, SMBus 32)
    0x1533: {0x10: 0xFFFFFFC1, 0x14: 0xFFFFFFE1},  # (the M7101's, where the model has the
    0x1543: {0x10: 0xFFFFFFC1, 0x14: 0xFFFFFFE1},  # M1533/M1543 at 3.0: see m7101_key)
    0x7010: {0x20: _IO16},
    0x7111: {0x20: _IO16},
    0x2411: {0x20: _IO16},
    0x2421: {0x20: _IO16},
    0x2413: {0x20: _IO16},
    0x2423: {0x20: _IO16},
    0x24D3: {0x20: _IO16},
    0x27DA: {0x20: 0xFFFFFFE1},  # (ICH7 SMBus: 32 ports)
    **dict.fromkeys(ich_usb.UHCI, {0x20: 0xFFFFFFE1}),
    ich_usb.EHCI: {0x10: 0xFFFFFC00},
    # (ICH7 SATA in native mode)
    0x27C0: dict.fromkeys((0x10, 0x18), 0xFFFFFFF9)
    | dict.fromkeys((0x14, 0x1C), 0xFFFFFFFD)
    | {0x20: _IO16},
    0x24DB: {0x20: _IO16},
    0x24C3: {0x20: _IO16},
    0x24CB: {0x20: _IO16},
    0x24C5: {0x10: 0xFFFFFF01, 0x14: 0xFFFFFFC1},
    0x24D5: {0x10: 0xFFFFFF01, 0x14: 0xFFFFFFC1},
    0x1111: {0x10: 0xFF000008, 0x30: 0xFFFF0000},  # the plain VGA card (16 MB, 64 KB ROM)
    0x2415: {0x10: 0xFFFFFF01, 0x14: 0xFFFFFFC1},
    0x2425: {0x10: 0xFFFFFF01, 0x14: 0xFFFFFFC1},
    0x2443: {0x20: _IO16},
    0x244B: {0x20: _IO16},  # ICH2 SMBus and IDE (Tiga T-815E)
    0x2445: {0x10: 0xFFFFFF01, 0x14: 0xFFFFFFC1},
    0x7121: {0x10: 0xFC000008, 0x14: 0xFFF80000},
    0x7123: {0x10: 0xFC000008, 0x14: 0xFFF80000},
    0x7125: {0x10: 0xFC000008, 0x14: 0xFFF80000},
}  # SMBus controller: register with its I/O base


# SPD geometry of single-sided PC100 SDRAM DIMMs: MB -> (row bits, column bits, chip width,
# internal banks, bank density byte)
SPD_GEOMETRY = {
    16: (11, 9, 8, 2, 0x04),
    32: (12, 8, 16, 4, 0x08),
    64: (12, 9, 8, 4, 0x10),
    128: (12, 10, 8, 4, 0x20),
}


# DDR SDRAM (PC3200) DIMMs: MB -> (row bits, column bits, chip width, density byte)
DDR_GEOMETRY = {64: (12, 9, 16, 0x10), 128: (13, 9, 16, 0x20), 256: (13, 10, 8, 0x40)}


def _spd_ddr(mb: int) -> bytes:
    """SPD EEPROM of a single-sided DDR400 DIMM (CL 3, 4 internal banks)."""
    rows, cols, width, density = DDR_GEOMETRY.get(mb, DDR_GEOMETRY[64])
    spd = bytearray(256)
    spd[0:42] = bytes(
        [
            0x80,
            0x08,
            0x07,
            rows,
            cols,
            0x01,
            0x40,
            0x00,
            0x04,
            0x50,
            0x70,
            0x00,
            0x82,
            width,
            0x00,
            0x01,
            0x0E,
            0x04,
            0x1C,
            0x01,
            0x02,
            0x20,
            0xC1,
            0x60,
            0x70,
            0x75,
            0x75,
            0x3C,
            0x28,
            0x3C,
            0x28,
            density,
            0x60,
            0x60,
            0x40,
            0x40,
            0x00,
            0x00,
            0x00,
            0x00,
            0x00,
            0x37,
        ]
    )
    spd[42], spd[43], spd[44], spd[45] = 0x46, 0x28, 0x28, 0x50
    spd[62] = 0x10
    spd[63] = sum(spd[:63]) & 0xFF
    return bytes(spd)


def registered_ddr_spd(mb: int) -> bytes:
    """SPD EEPROM of a registered DDR266 DIMM with ECC (CL 2.5), as server boards take them."""
    spd = bytearray(_spd_ddr(mb))
    spd[6], spd[9], spd[10], spd[11] = 0x48, 0x75, 0x75, 0x02  # 72 bits, 7.5 ns, ECC
    spd[14], spd[18], spd[21] = 0x08, 0x0C, 0x26  # (CL 2 and 2.5; registered, with a PLL)
    spd[23:27] = bytes((0xA0, 0x75, 0x00, 0x00))
    spd[27:31] = bytes((0x50, 0x3C, 0x50, 0x2D))
    spd[63] = sum(spd[:63]) & 0xFF
    return bytes(spd)


def _spd(mb: int, pc133: bool = False) -> bytes:
    """SPD EEPROM of a single-sided PC100 SDRAM DIMM of the emulated RAM's size, for BIOSes
    that size memory from the DIMMs' SPD data over the SMBus; or a PC133 one (the 845 takes
    only PC133 SDRAM: Fujitsu-Siemens D1326's Phoenix checks cycle time 7.5 ns and access
    time 5.4 ns and retries its memory sizing for good otherwise)."""
    rows, cols, width, banks, density = SPD_GEOMETRY.get(mb, SPD_GEOMETRY[16])
    spd = bytearray(256)
    spd[0:36] = bytes(
        [
            0x80,
            0x08,
            0x04,
            rows,
            cols,
            0x01,
            0x40,
            0x00,
            0x01,
            0xA0,
            0x60,
            0x00,
            0x80,
            width,
            0x00,
            0x01,
            0x8F,
            banks,
            0x06,
            0x01,
            0x01,
            0x00,
            0x0E,
            0xA0,
            0x60,
            0x00,
            0x00,
            0x14,
            0x0F,
            0x14,
            0x32,
            density,
            0x20,
            0x10,
            0x20,
            0x10,
        ]
    )
    spd[62] = 0x12  # SPD revision 1.2
    spd[63] = sum(spd[:63]) & 0xFF
    spd[126], spd[127] = 0x64, 0xAF  # 100 MHz, CAS 2/3
    if pc133:  # cycle time 7.5 ns, access time 5.4 ns at CL 3; 10 ns / 6 ns at CL 2
        spd[9], spd[10], spd[23], spd[24], spd[126] = 0x75, 0x54, 0xA0, 0x60, 0x85
        spd[63] = sum(spd[:63]) & 0xFF
    return bytes(spd)


# SiS chipsets: host bridge ID -> devices (device, function, ID, class). The 85C496/497 (486)
# answers as device 5 (IDSEL AD16)
SIS_CHIPSETS = {
    0x5597: [(0, 0, 0x5597, 0x060000), (1, 0, 0x0008, 0x060100), (1, 1, 0x5513, 0x010180)],
    0x5511: [(0, 0, 0x5511, 0x060000), (1, 0, 0x0008, 0x060100), (1, 1, 0x5513, 0x01018A)],
    0x0496: [(5, 0, 0x0496, 0x060000)],
    0x0406: [(0, 0, 0x0406, 0x060000), (1, 0, 0x0008, 0x060100)],  # 5501/5502 and 5503
}
# the 5501 where the ROM does not name it (Supermicro, AMIBIOS 10/10/94): its boot block's
# "mov dx,<register> / mov di,<return>" for the 5503's 40h (device 1) and the shadow RAM's 53h
SIS_501_BOOT = (bytes.fromhex("ba4008bf"), bytes.fromhex("ba5300bf"))


# VIA south bridge's general purpose inputs (PM I/O 48h-4Bh): pulled up, no jumper set. AMI on
# naraa-108 (VT82C686) reads 49h bit 2 low as its manufacturing mode (no error pause, no setup).
# Two are low, as those boards must have them: 49h bit 3 (halley32 goes into its recovery when
# it and 48h bit 2 are high) and 4Ah bit 5 (the VT693 board CBVC105E reads it high as "set the
# clock generator", does so, resets the board and asks again, forever).
VIA_GPI = b"\xff\xf7\xdf\xff"
# The clock generator (SMBus 69h) as a block read gives it: [0] the byte count (0: 8 bytes), then
# byte 0 on. Byte 6 is the vendor (low nibble 1: ICS), byte 7 the device (28h). MSI's 6398 takes
# its settings from a table by these two, or by the vendor 8 (Cypress) alone; for an unknown
# chip it reads behind the end of that table and overwrites its own code.
CLOCK_CHIP = bytes(7) + b"\x01\x28" + bytes(247)
# SiS host bridges' IDs as in configuration space
SIS_5600, SIS_630 = b"\x39\x10\x00\x56", b"\x39\x10\x30\x06"
SIS_5511, SIS_5597 = b"\x39\x10\x11\x55", b"\x39\x10\x97\x55"
SIS_501 = b"\x39\x10\x06\x04"
# SiS 6205 (1039:0205), the VGA on the board that shares the 5511's RAM: its ID with its place,
# device 13h function 0, in POST's list of the video BIOSes in the ROM (AMI, c55aio06)
SIS_6205_AT_13 = b"\x39\x10\x05\x02\x98"


# UMC 486 chipset (UM8881F host bridge, UM8886 ISA bridge): device, function, ID, class.
# AMI's compressed BIOSes for it name no IDs; their boot block addresses device 16's
# configuration space (or eax,80008000h) to set up the shadow RAM.
UMC_CHIPSET = [(16, 0, 0x8881, 0x060000), (18, 0, 0x886A, 0x060100)]
# Siemens Nixdorf PCD-5T (two Pentiums, EISA) sets the 82434NX's memory control register, 57h,
# through mechanism #2's port C057h; the PCEB's registers go to ports C1xxh, device 1
NX_EISA_ACCESS = bytes.fromhex("ba57c0ec0c10e6e6ee")
# chipsets known by the device their boot block addresses (or eax,8000xx00h), for compressed
# BIOSes whose IDs are only in the unpacked code (or not at all)
BOOT_ACCESS: dict[bytes, int | str] = {
    bytes.fromhex("660d00800080"): "umc",  # device 16: UMC 8881
    # (also as mov eax,80008050h and mov eax,800090A0h: device 16 register 50h and device 18
    # register A0h of the UMC 8881/8886, PhoenixBIOS 4.0 on 881032j and 881avio)
    bytes.fromhex("66b850800080"): "umc",
    bytes.fromhex("66b8a0900080"): "umc",
    bytes.fromhex("660d00280080"): 0x0496,  # device 5: SiS 85C496
    # (Intel's Express BIOS packs all but its boot block; mov eax,80002850h and mov
    # ebx,8000A060h: device 5 register 50h, device 20 register 60h)
    bytes.fromhex("66b850280080"): "420EX",
    bytes.fromhex("66bb60a00080"): "450GX",
    # (the host's revision read through mechanism #2, port C008h, and CFAh cleared: Dell
    # OptiPlex 560/L)
    bytes.fromhex("ba08c0ec0ac07406bafa0c"): "430NX",
    # (its cache and memory registers 54h, 50h and 52h set through ports C0xxh: Dell
    # PowerEdge EL 5133)
    bytes.fromhex("ba54c0b004eeb250ec24fbee0f09ba52c0ec0c8a24daee"): "430NX",
    NX_EISA_ACCESS: "430NX EISA",
}
# Dell's Workstation 610 (440GX and PIIX4), all but the boot block packed: "mov eax,80003BD0h",
# the SMBus function of a PIIX4 at 7:3
BX_BOOT_ACCESS = bytes.fromhex("66b8d03b0080")
# VLSI's VL82C59x "SuperCore": the memory banks' sizes and enable bits in its registers 58h and
# 5Ch, "mov eax,80000058h / out dx,eax / mov dx,0CFCh / mov ax,3333h" and "mov eax,8000005Ch"
# (HP Vectra VL series 3)
SUPERCORE_ACCESS = (
    bytes.fromhex("66b85800008066efbafc0cb83333"),
    bytes.fromhex("66b85c00008066efbafc0c66b8"),
)
# Western Digital's WD76C10 (386SX/286 boards with the WD7600 set): word registers at ports
# xx72h with their values after a reset, open only while DAh is in the lock register, F073h
WD76C10_UNLOCK = bytes.fromhex("ba73f0b0daee")  # "mov dx,F073h; mov al,DAh; out dx,al"
WD76C10_REGS = {
    **{0x1072: 0x1000, 0x1872: 0x00CA, 0x2072: 0, 0x2872: 0, 0x3072: 0, 0x3872: 0, 0x4072: 0},
    **{0x4872: 0, 0x5072: 0, 0x5872: 0, 0x6072: 0, 0x6872: 0, 0x8872: 0, 0xC072: 0},
}
# the PIIX's XBCS (4Eh-4Fh) after a hard reset: Dell's boot block tells one by it
PIIX_XBCS = {0x122E: 0x03, 0x7000: 0x03, 0x7110: 0x03}
# the Intel chipsets of BOOT_ACCESS: (device, function, device ID, class, revision). Two have
# the PAM registers (59h-5Fh) not in device 0: the 82420EX (one device for host and ISA bridge)
# and the 450GX (its memory controller; the PCI bridge, 82454GX, and the SIO.A beside it)
BOOT_CHIPSETS: dict[str, tuple[tuple[int, int, int, int, int], ...]] = {
    "430NX": ((0, 0, 0x04A3, 0x060000, 0x11), (2, 0, 0x0484, 0x060100, 0x03)),
    "430NX EISA": ((0, 0, 0x04A3, 0x060000, 0x11), (1, 0, 0x0482, 0x060200, 0x03)),
    "420EX": ((5, 0, 0x0486, 0x060000, 0x01),),
    "450GX": (
        (20, 0, 0x84C5, 0x050000, 0x04),
        (25, 0, 0x84C4, 0x060000, 0x04),
        (14, 0, 0x0484, 0x060100, 0x88),
    ),
}


def _umc_devices(rom: bytes) -> dict[tuple[int, int], bytearray]:
    out = {}
    for dev, fn, device_id, cls in UMC_CHIPSET:
        cfg = bytearray(256)
        cfg[0:4] = struct.pack("<HH", 0x1060, device_id)
        cfg[8:12] = struct.pack("<I", cls << 8 | 0x04)
        out[(dev, fn)] = cfg
    return out


def _named(rom: bytes, vendor: int, device_id: int) -> bool:
    return bool(
        rom.count(struct.pack("<HH", vendor, device_id))
        or rom.count(struct.pack("<HH", device_id, vendor))
    )


def _via_devices(rom: bytes) -> dict[tuple[int, int], bytearray]:
    """A VIA chipset if the ROM names one of its south bridges, else nothing."""
    south = next((i for i in VIA_SOUTH if _named(rom, 0x1106, i)), None)
    if south is None:
        # AMI's compressed BIOSes of 1996-2003 often name no chipset IDs (their chipset code
        # addresses the devices by number): taken as a VIA 686 board, which is enough for
        # POST on many of them (VIA and SiS boards alike: plain RAM shadow, flat memory)
        if not re.search(rb"AMIBIOSC0(?:62[6-9]|700)", rom):
            return {}
        south = 0x0686
    host = next(
        (i for i in VIA_HOSTS if _named(rom, 0x1106, i)),
        0x3123 if VIA_SOUTH[south] == 17 else 0x0691,
    )
    agp = (0x1106, 0xB091)
    host_vendor = 0x1106
    amd756 = any(_named(rom, 0x1022, i) for i in AMD756)
    for amd_host, amd_agp in AMD_HOSTS.items():  # an AMD north bridge beside a VIA south
        if _named(rom, 0x1022, amd_host) or (amd_host == 0x7006 and amd756):
            host_vendor, host, agp = 0x1022, amd_host, (0x1022, amd_agp)
            break
    dev = VIA_SOUTH[south]
    out = {}
    functions = [
        ((0, 0), (host_vendor, host), 0x060000),
        ((1, 0), agp, 0x060400),
        ((dev, 0), (0x1106, south), 0x060100),
        ((dev, 1), (0x1106, 0x0571), 0x01018A),
    ]
    if south in (0x0686, 0x0596):  # USB, power management, AC'97 and MC'97 functions: BIOSes
        # write the board's subsystem ID to the codec functions and wait for the write to end
        functions += [
            ((dev, 2), (0x1106, 0x3038), 0x0C0300),
            ((dev, 3), (0x1106, 0x3038), 0x0C0300),
            ((dev, 4), (0x1106, 0x3057), 0x068000),
            ((dev, 5), (0x1106, 0x3058), 0x040100),
            ((dev, 6), (0x1106, 0x3068), 0x078000),
        ]
    if south in VIA_SOC_HOSTS:  # VX855/CX700: the host bridge has eight functions (DRAM
        # control at 3, power management at 4 ...), IDs f000h + the base ID
        base = VIA_SOC_HOSTS[south]
        functions = [((0, f), (0x1106, f << 12 | base), 0x060000) for f in range(8)] + functions[1:]
    for key, (vendor, device_id), cls in functions:
        cfg = bytearray(256)
        cfg[0:4] = struct.pack("<HH", vendor, device_id)
        cfg[8:12] = struct.pack("<I", cls << 8 | 0x01)
        cfg[0x0E] = {
            (1, 0): 0x01,
            (dev, 0): 0x80,
            (0, 0): 0x80 if south in VIA_SOC_HOSTS else 0,
        }.get(key, 0)
        for reg, (mask, value) in STRAPS.get(device_id, {}).items():
            cfg[reg] = cfg[reg] & ~mask | value
        if south == 0x0686 and key == (dev, 3):
            # 43h bits 0-2: this power-up was asked for (power button or wake). MSI MS-6316's
            # boot block reads it and, all clear (AC power just applied), switches the board
            # off with SLP_EN to wait for the button
            cfg[0x43] |= 0x01
        out[key] = cfg
    return out


def _sis_devices(host: int) -> dict[tuple[int, int], bytearray]:
    out = {}
    for dev, fn, device_id, cls in SIS_CHIPSETS[host]:
        cfg = bytearray(256)
        cfg[0:4] = struct.pack("<HH", 0x1039, device_id)
        cfg[8:12] = struct.pack("<I", cls << 8 | 0x01)
        cfg[0x0E] = 0x80 if (dev, fn) == (1, 0) else 0
        out[(dev, fn)] = cfg
    return out


def _boot_sum_skipped(rom: bytes) -> bytes:
    """AMI boot blocks of about 1995 add up F000:E000-FFFF as dwords and stop with "loop ... /
    jne $" when the sum is not 0. A modified image fails it (Am5tRG2, AMI 07/15/95), and its
    setup is still worth seeing: that halt is left out."""
    top = rom[-0x2000:]
    if len(top) < 0x2000 or not sum(struct.unpack("<2048I", top)) & 0xFFFFFFFF:
        return rom
    m = BOOT_SUM_HALT.search(top)
    if m is None:
        return rom
    at = len(rom) - 0x2000 + m.start() + 2
    return rom[:at] + b"\x90\x90" + rom[at + 2 :]


# SiS north bridges in front of a 96x MuTIOL south bridge (device 2), and ALi/ULi south bridges
# of the M1563 family with the north bridges beside them: AMIBIOS 7 boards whose generic VIA
# tables would otherwise win (IDs from pci.ids)
SIS_MUTIOL_HOSTS = (
    0x0645,
    0x0646,
    0x0648,
    0x0649,
    0x0650,
    0x0651,
    0x0655,
    0x0661,
    0x0662,
    0x0730,
    0x0735,
    0x0745,
    0x0755,
    0x0760,
    0x0761,
)
SIS_MUTIOL_SOUTH = {0x0961: 1, 0x0962: 2, 0x0963: 3, 0x0964: 4, 0x0965: 5}  # id -> revision
ALI_VENDORS = (0x10B9, 0x1025)
ALI_SOUTH = (0x1563, 0x1575, 0x1573, 0x1533, 0x1535, 0x1543)
ALI_HOSTS = (0x1681, 0x1687, 0x1689, 0x1695, 0x1697, 0x1671, 0x1672, 0x1651, 0x1641, 0x1647)
# a PIIX4's GPI inputs (PM I/O 30h-33h): GPI1 and GPI9 high, the jumpers open (Gateway's
# AMIBIOS 6, 0AAES054: GPI1 low is the recovery jumper - its boot block looks for a
# diskette and beeps -, GPI9 low "NVRAM/CMOS/PASSWORD Cleared By Jumper")
PIIX4_GPI = 0x0202
FLASH_COMMANDS = (0xAA, 0x55, 0x80, 0x90, 0xA0, 0xF0)  # (JEDEC: see _flash_write)
# a chipset with its registers at F2h (index) and F3h, as ACC Micro's: their read routine
ACC_PORTS = (b"\xeb\x00\xe6\xf2\xeb\x00\xe4\xf3", b"\xe6\xf2\xe4\xf3")
# Intel's 28F001BX-T, a 128 KB flash chip of 1992-97 with its parameter block for the ESCD at
# 1D000h: AMI's boot block identifies it, and finds its module chain below that block then
# (romo130; without an answer it looks for the chain below 1E000h, where nothing is)
INTEL_FLASH_ID = b"\x89\x94"
INTEL_FLASH_2M_ID = b"\x89\x7c"  # its 28F002BX-T
AMD_FLASH_ID = b"\x01\xb0"  # (Am29F002T)
# the PIIX, PIIX3 and PIIX4, whose 4Eh bit 2 lets writes through to the BIOS chip
PIIX_IDS = (b"\x86\x80\x2e\x12", b"\x86\x80\x00\x70", b"\x86\x80\x10\x71")
# an ICH's status registers in the PM I/O space: PM1, GPE0, SMI and TCO
PM_STATUS = (0, 1, 0x28, 0x29, 0x2A, 0x2B, 0x34, 0x35, 0x64, 0x65, 0x66, 0x67)
# and a SiS 630's or 96x's: PM1, both GPE, legacy event and device activity status
SIS_PM_STATUS = (0x00, 0x01, 0x20, 0x21, 0x30, 0x31, 0x40, 0x41, 0x44, 0x45)
# the south bridges with their GPI inputs at 48h-4Bh of the PM I/O space
VT823X = [
    b"\x06\x11" + bytes(id_)
    for id_ in (b"\x74\x30", b"\x09\x31", b"\x47\x31", b"\x77\x31", b"\x27\x32")
]
# the M7101's input pins in 7Fh on Aladdin V boards: bit 7 high, the CMOS clear jumper open
# (Gateway's AMIBIOS 6, 0AAQM022 and MSI A5189: "NVRAM/CMOS/PASSWORD Cleared By Jumper")
ALADDIN_GPI = 0x80
# ServerWorks AMIBIOS 7 boards: their POST's own table of CNB20 registers (_serverworks_devices)
SERVERWORKS_TABLE = b"CNB BootBlock Table"
# ServerWorks Grand Champion SL (Gigabyte 8EGXRP): the host's ID, then others of the chipset, in
# POST's list of devices
GRAND_CHAMPION = b"\x66\x11\x17\x00\x66\x11"
# ST's STPC Client (a 486 core with chipset and graphics in one chip): the shadow registers in
# the boot block's table for ports 22h/23h (index, bits kept, bits set); up to 29h, as other
# chipsets' tables have 25h-28h all zero too
STPC_TABLE = bytes.fromhex("250000 260000 270000 28001C 2904C0")
# its POST asks whether the ID flag (EFLAGS bit 21) can be changed: "pushfd / pop eax / test
# eax,200000h / je / xor eax,eax / cpuid". The STPC's core has no CPUID, it seems (only
# so POST finds its STPC type); Unicorn's always has: the je (no CPUID) becomes a jmp
CPUID_TEST = bytes.fromhex("669C665866A90000200074396633C00FA2")
# PicoPower Vesuvius-LS (Pentium notebooks): the PT86C521 system controller's registers have a
# 16-bit index at 24h and 16-bit data at 26h (out 24h,ax ; in ax,26h); the PT86C523 PCI-to-ISA
# bridge's are reached through the same ports with 8-bit accesses
VESUVIUS_CODE = b"\xe7\x24\xe5\x26"
VESUVIUS_BANKS = (0x202, 0x203, 0x205, 0x206, 0x208, 0x209, 0x20B, 0x20C)  # DRAM banks 0-7
# SiS 5600: AMI's boot block sets a DRAM bank up as SDRAM ("or al,0CBh / mov di,<return> / jmp":
# the kind in bits 7-6 of 60h-62h, which the later SiS chipsets do not have)
SIS5600_SDRAM = re.compile(rb"\x0c\xcb\xbf..\xe9", re.DOTALL)
# Intel's 450NX (AMI's own server boards ser770, ser782): their boot block opens the F segment
# in register 61h ("mov ax,6130h / wbinvd"), the first of the MIOC's memory attribute registers
NX450_CODE = b"\xb8\x30\x61\x0f\x09"
# other ALi host bridges (Aladdin III/IV, Pro/Pro II, TNT2, MAGiK 1): no Aladdin V set for them
# (the M1531 alone gives the Aladdin IV set: _aladdin_host)
OTHER_ALI_HOSTS = (0x1511, 0x1521, 0x1531, 0x1621, 0x1631, 0x1632, 0x1644, 0x1646, 0x1661)
# M1541: the digital PLLs of its SDRAM and AGP clocks, the delay stage in bits 6-0 and in bit 7
# (read only) whether the feedback clock is ahead of the reference clock. v72en2d looks for the
# last stage at which it is; the stages themselves depend on the board (here a free choice)
M1541_PLLS = (0xF5, 0xF6)
M1541_AHEAD = range(0x10, 0x20)
# (device, function) -> the configuration register their POST writes the SMBus base to
CHIP_SMBUS_BAR = {(2, 1): 0x20, (3, 0): 0x80}
# SiS 96x SMBus registers -> the host model's (VIA/ICH layout): writes and reads
SIS_SMBUS_WRITE = {0: 0, 3: 2, 4: 4, 5: 3, 8: 5, 9: 6}
SIS_SMBUS_READ = {0: 0, 4: 4, 5: 3, 8: 5, 9: 6, 10: 7}


def pci_config(vendor: int, device_id: int, cls: int, rev: int = 1, header: int = 0) -> bytearray:
    cfg = bytearray(256)
    cfg[0:4] = struct.pack("<HH", vendor, device_id)
    cfg[8:12] = struct.pack("<I", cls << 8 | rev)
    cfg[0x0E] = header
    return cfg


def _sis_mutiol_devices(rom: bytes, host: int) -> dict[tuple[int, int], bytearray]:
    """A SiS 645/650-era host at 0.0, its AGP bridge at 1.0, the 96x south bridge at 2.0 with
    IDE, USB, audio, modem and SMBus functions."""
    south = next((i for i in SIS_MUTIOL_SOUTH if _named(rom, 0x1039, i)), 0x0963)
    return {
        (0, 0): pci_config(0x1039, host, 0x060000),
        (1, 0): pci_config(0x1039, 0x0001, 0x060400, header=0x01),
        (2, 0): pci_config(0x1039, south, 0x060100, SIS_MUTIOL_SOUTH[south], header=0x80),
        (2, 1): pci_config(0x1039, 0x5513, 0x01018A),
        (2, 2): pci_config(0x1039, 0x7001, 0x0C0300),
        (2, 3): pci_config(0x1039, 0x7001, 0x0C0300),
        (2, 5): pci_config(0x1039, 0x7012, 0x040100),
        (2, 6): pci_config(0x1039, 0x7013, 0x070300),
        (2, 7): pci_config(0x1039, 0x0016, 0x0C0500),
    }


def _sis_5600_devices() -> dict[tuple[int, int], bytearray]:
    """SiS 5600 (Slot 1, PCChips M747) with the SiS 5595 south bridge: the host and the IDE
    function at 0, the ISA bridge and its power management unit at 1, the AGP bridge at 2. The
    registers used here are those of the SiS 620 (datasheet of 1999), its successor, but for
    the DRAM types (_sis5600_bank_read)."""
    return {
        (0, 0): pci_config(0x1039, 0x5600, 0x060000, header=0x80),
        (0, 1): pci_config(0x1039, 0x5513, 0x01018A, 0xD0),
        (1, 0): pci_config(0x1039, 0x0008, 0x060100, header=0x80),
        (1, 1): pci_config(0x1039, 0x0009, 0xFF0000),
        (1, 2): pci_config(0x1039, 0x7001, 0x0C0310, 0x11),
        (2, 0): pci_config(0x1039, 0x0001, 0x060400, header=0x01),
    }


def _ali_m1563_devices(rom: bytes) -> dict[tuple[int, int], bytearray]:
    """An ALi/ULi M1681-class host at 0.0, its AGP bridge at 1.0, the M1563 south bridge at
    3.0 with IDE, USB, audio, modem, Ethernet and PMU functions."""
    host = next((i for i in ALI_HOSTS if any(_named(rom, v, i) for v in ALI_VENDORS)), 0x1681)
    south = next((i for i in ALI_SOUTH if any(_named(rom, v, i) for v in ALI_VENDORS)), 0x1563)
    v = 0x10B9 if _named(rom, 0x10B9, south) else 0x1025
    return {
        (0, 0): pci_config(v, host, 0x060000),
        (1, 0): pci_config(v, 0x5246, 0x060400, header=0x01),
        (3, 0): pci_config(v, south, 0x060100, 0xC3, header=0x80),
        (3, 1): pci_config(v, 0x5229, 0x01018A),
        (3, 2): pci_config(v, 0x5237, 0x0C0300),
        (3, 3): pci_config(v, 0x5237, 0x0C0300),
        (3, 4): pci_config(v, 0x5451, 0x040100),
        (3, 5): pci_config(v, 0x5453, 0x070300),
        (3, 6): pci_config(v, 0x5261, 0x020000),
        (3, 7): pci_config(v, 0x7101, 0x068000),
    }


def _aladdin_devices(rom: bytes, host_id: int) -> dict[tuple[int, int], bytearray]:
    """ALi's Aladdin V or IV (Socket 7): the M1541 or M1531 host at 0.0 (DRAM row 0 ending at
    8 MB), the M5243 AGP bridge at 1.0 (Aladdin V only), the M7101 power management unit at
    3.0, the M1533 or M1543 south bridge at 7.0 and its M5229 IDE at 0Fh."""
    south = 0x1543 if any(_named(rom, v, 0x1543) for v in ALI_VENDORS) else 0x1533
    host = pci_config(0x10B9, host_id, 0x060000, 4)
    host[0x60], host[0x61] = 0x07, 0x40
    pmu = pci_config(0x10B9, 0x7101, 0x068000)
    pmu[0x7F] = ALADDIN_GPI  # (see _pci_write)
    devices = {
        (0, 0): host,
        (3, 0): pmu,
        (7, 0): pci_config(0x10B9, south, 0x060100, 0xC3),
        (15, 0): pci_config(0x10B9, 0x5229, 0x01018A, 0xC1),
    }
    if host_id == 0x1541:
        devices[(1, 0)] = pci_config(0x10B9, 0x5243, 0x060400, header=0x01)
    if host_id == 0x1621:  # (Aladdin Pro II: its AGP bridge is the M5247)
        devices[(1, 0)] = pci_config(0x10B9, 0x5247, 0x060400, header=0x01)
    return devices


def _serverworks_devices() -> dict[tuple[int, int], bytearray]:
    """ServerWorks (AMIBIOS 7 boards with the "CNB BootBlock Table", whose ROMs name no IDs):
    the CNB20LE (1166:0009) as four host bridges 0.0-0.3 with their bus numbers in 44h/45h
    (0, 1, 2, 3: AMI's POST scans up to 0.3's 45h, all 256 buses while it read FFh, again on
    every code from A7h on), the OSB4 at 0Fh.0 and its IDE at 0Fh.1, and a PCI VGA card at
    2.0 (without one POST wrote its text into B0000 for a monochrome display). See STRAPS
    and SELF_CLEARING for 90h and 7Bh."""
    devices = {}
    for fn in range(4):
        host = pci_config(0x1166, 0x0009, 0x060000, 6, header=0x80 if fn == 0 else 0)
        host[0x44] = host[0x45] = fn
        host[0x90] = 0x01
        devices[(0, fn)] = host
    devices[(2, 0)] = pci_config(0x1234, 0x1111, 0x030000)  # (QEMU's standard VGA)
    devices[(15, 0)] = pci_config(0x1166, 0x0200, 0x060100, 0x50, header=0x80)
    devices[(15, 1)] = pci_config(0x1166, 0x0211, 0x01018A, 0)
    return devices


def _champion_devices() -> dict[tuple[int, int], bytearray]:
    """The Reliance (later ServerWorks) host of 1998 with two bridges, at 0:0 and 0:11h, and an
    ISA bridge at 0:0Fh, as NEC's Express5800 HX4100 sets them up by number. POST looks for a
    device 1166:0100 until it finds one; that this is the ISA bridge, and the hosts' IDs, are a
    guess."""
    devices = {
        (0, 0): pci_config(0x1166, 0x0008, 0x060000),
        (15, 0): pci_config(0x1166, 0x0100, 0x060100),
        (17, 0): pci_config(0x1166, 0x0005, 0x060000),
    }
    devices[(17, 0)][0x44] = devices[(17, 0)][0x45] = 0x80
    return devices


def grand_champion_devices() -> dict[tuple[int, int], bytearray]:
    """ServerWorks Grand Champion SL: the host 1166:0017 with its DDR training engine in function
    1, the CSB6 south bridge at 0Fh and a PCI VGA card (the functions the boot block sets up; it
    writes the CSB6's IDs into the subsystem IDs)."""
    devices = {(0, 0): pci_config(0x1166, 0x0017, 0x060000, 0x32, header=0x80)}
    devices[(0, 0)][0x44] = devices[(0, 0)][0x45] = 0
    devices[(0, 1)] = pci_config(0x1166, 0x0017, 0x060000, 0)
    devices[(2, 0)] = pci_config(0x1234, 0x1111, 0x030000)  # (QEMU's standard VGA)
    devices[(15, 0)] = pci_config(0x1166, 0x0203, 0x060000, 0xA0, header=0x80)
    devices[(15, 1)] = pci_config(0x1166, 0x0213, 0x01018A, 0xA0)
    devices[(15, 2)] = pci_config(0x1166, 0x0221, 0x0C0310, 5)
    devices[(15, 3)] = pci_config(0x1166, 0x0227, 0x060100, 0)
    return devices


def _aladdin_host(rom: bytes, devices: dict[tuple[int, int], bytearray]) -> int | None:
    """The Aladdin host for a board for which only the VIA fallback set or nothing was found:
    the M1531 (Aladdin IV) or M1621 (Aladdin Pro II) where the ROM names it alone, the M1561
    (Aladdin 7, with ArtX graphics) by the name in its ACPI table, the M1541 (Aladdin V) where
    it names an M1533/M1543 south bridge and no other ALi host (or the M1541 itself); else
    None."""
    if devices and not any(c[0:2] == b"\x06\x11" for c in devices.values()):
        return None
    named = [i for i in ALI_HOSTS + OTHER_ALI_HOSTS if any(_named(rom, v, i) for v in ALI_VENDORS)]
    if named in ([0x1531], [0x1621]):
        return named[0]
    if named:
        return None  # (Aladdin TNT2 boards and others: 754series, 010913s)
    if any(_named(rom, v, i) for i in (0x1533, 0x1543, 0x1541) for v in ALI_VENDORS):
        return 0x1561 if b"M1561" in rom else 0x1541
    return None


def registered_sdram_spd(mb: int) -> bytes:
    """SPD EEPROM of a registered PC133 DIMM with ECC, as server boards take them."""
    spd = bytearray(_spd(mb, pc133=True))
    spd[6], spd[11], spd[21] = 72, 0x02, 0x1F  # 72 bits, ECC, registered with a PLL
    spd[63] = sum(spd[:63]) & 0xFF
    return bytes(spd)


def _dimm_spd(host_id: int, ram_mb: int) -> bytes:
    """The SPD EEPROM of the DIMM that a board with this host takes."""
    if host_id == 0x0017:
        return registered_ddr_spd(ram_mb)
    if host_id in DDR_HOSTS:
        return _spd_ddr(ram_mb)
    return _spd(ram_mb, pc133=host_id in PC133_HOSTS)


def _pci_devices(rom: bytes) -> dict[tuple[int, int], bytearray]:
    """The chipset devices (see _named_devices); a VIA set where the ROM names a SiS MuTIOL
    host or an ALi/ULi M1563-family south bridge is that chipset's instead."""
    devices = _named_devices(rom)
    if GRAND_CHAMPION in rom:
        return grand_champion_devices()
    if STPC_TABLE in rom:
        return _stpc_devices()
    if NX450_CODE in rom:  # the MIOC at 0:10h, the PCI bridge to bus 0 (PXB) at 0:12h
        devices.pop((0, 0), None)
        devices.pop((1, 0), None)
        devices[(16, 0)] = pci_config(0x8086, 0x84CA, 0x060000)
        devices[(18, 0)] = pci_config(0x8086, 0x84CB, 0x060000)
        return devices
    if SERVERWORKS_TABLE in rom and (
        not devices or any(c[0:2] == b"\x06\x11" for c in devices.values())
    ):
        return _serverworks_devices()
    if not devices and (pins := FLASH_BANK_PCI.search(rom)):
        # a Siemens Nixdorf Primergy (D992): 440FX and PIIX3 by the registers POST writes, no
        # ID in the ROM. The chip with the flash's address lines keeps its registers and has no
        # known ID (FFFFh: not found by a scan); inputs are high (46h bit 1 low would ask for
        # the boot block's recovery)
        devices[(0, 0)] = pci_config(0x8086, 0x1237, 0x060000, 2)
        devices[(1, 0)] = pci_config(0x8086, 0x7000, 0x060100, header=0x80)
        devices[(1, 1)] = pci_config(0x8086, 0x7010, 0x010180)
        devices[(pins[1][0] >> 3, pins[1][0] & 7)] = bytearray(b"\xff" * 256)
        return devices
    if not devices and ESC_FLASH in rom:  # (named nowhere: by the registers POST writes)
        devices[(0, 0)] = pci_config(0x8086, 0x1250, 0x060000, 3)
        devices[(11, 0)] = pci_config(0x8086, 0x0482, 0x060200, 5)
        return devices
    if not devices and FLASH_BANK_PORT in rom:
        # a Siemens Nixdorf PCD-6 (D931): 450KX/GX by the registers POST writes, no ID in the
        # ROM: memory controller at 0:14h, bridge to PCI bus 0 at 0:19h, the ISA bridge at 0:0
        devices[(0, 0)] = pci_config(0x8086, 0x0484, 0x060100)
        devices[(0x14, 0)] = pci_config(0x8086, 0x84C5, 0x050000, 4)
        devices[(0x19, 0)] = pci_config(0x8086, 0x84C4, 0x060000, 4)
        return devices
    if not devices and ORION_BOOT in rom:
        # Dell's Dimension XPS Pro (1996, Intel's Express BIOS): 450KX and PIIX3 (at device 2) by
        # the registers its boot block writes; no ID in the ROM, its body is packed
        devices[(2, 0)] = pci_config(0x8086, 0x7000, 0x060100, header=0x80)
        devices[(2, 1)] = pci_config(0x8086, 0x7010, 0x010180)
        devices[(0x14, 0)] = pci_config(0x8086, 0x84C5, 0x050000, 4)
        devices[(0x19, 0)] = pci_config(0x8086, 0x84C4, 0x060000, 4)
        return devices
    if not devices and TRENT_MARK in rom:
        # Apricot Trent (1998): 430HX and PIIX3 (at device 7) by the registers POST writes; the
        # ROM names no ID
        devices[(0, 0)] = pci_config(0x8086, 0x1250, 0x060000, 3)
        devices[(7, 0)] = pci_config(0x8086, 0x7000, 0x060100, header=0x80)
        devices[(7, 1)] = pci_config(0x8086, 0x7010, 0x010180)
        return devices
    if not devices and rom.startswith(ICL_MARK):
        # Fujitsu ICL ErgoPro e452 (1996-97): 430VX and PIIX3 (at device 12) by the registers
        # POST writes; the ROM names no ID
        devices[(0, 0)] = pci_config(0x8086, 0x7030, 0x060000, 1)
        devices[(12, 0)] = pci_config(0x8086, 0x7000, 0x060100, header=0x80)
        devices[(12, 1)] = pci_config(0x8086, 0x7010, 0x010180)
        return devices
    if not devices and CHAMPION_SHADOW.search(rom):
        return _champion_devices()
    if SIS_PHOENIX in rom:  # (its packed setup names the host bridge; POST does not ask for it)
        return _sis_mutiol_devices(rom, 0x0655)
    if not devices and SAMURAI in rom:
        # Micron's Samurai: two host bridges at 0:18h and 0:19h (with the shadow registers, see
        # _samurai_pam), here with a PIIX4 at device 1; the ROM names no ID
        devices[(0x18, 0)] = pci_config(0x1042, 0x3000, 0x060000)
        devices[(0x19, 0)] = pci_config(0x1042, 0x3010, 0x060000)
        devices[(1, 0)] = pci_config(0x8086, 0x7110, 0x060100, header=0x80)
        devices[(1, 1)] = pci_config(0x8086, 0x7111, 0x010180)
        devices[(1, 2)] = pci_config(0x8086, 0x7112, 0x0C0300)
        devices[(1, 3)] = pci_config(0x8086, 0x7113, 0x068000)
        return devices
    if not devices and (chip := HP_CHIP.search(rom)) and chip[1] == b"\x96\x04":
        # HP Vectra XM 5/xxx: the ROM names no ID and addresses its bridges by number, the
        # PIIX3 at device 15 (without its IDE function, 15.1, whose resources it then edits,
        # POST wrote through a null pointer over its own memory list and never got out)
        devices[(0, 0)] = pci_config(0x8086, 0x1250, 0x060000)
        devices[(15, 0)] = pci_config(0x8086, 0x7000, 0x060100, header=0x80)
        devices[(15, 1)] = pci_config(0x8086, 0x7010, 0x010180)
        return devices
    if (aladdin := _aladdin_host(rom, devices)) is not None:
        return _aladdin_devices(rom, aladdin)
    if not any(c[0:2] == b"\x06\x11" for c in devices.values()):
        return devices
    for host in SIS_MUTIOL_HOSTS:
        if _named(rom, 0x1039, host):
            return _sis_mutiol_devices(rom, host)
    if any(_named(rom, v, i) for i in ALI_SOUTH for v in ALI_VENDORS):
        return _ali_m1563_devices(rom)
    # (0009h: the 5595's power management unit)
    if _named(rom, 0x1039, 0x0009) and SIS5600_SDRAM.search(rom):
        return _sis_5600_devices()
    return devices


def _stpc_devices() -> dict[tuple[int, int], bytearray]:
    """ST's STPC Client (the IDs are in POST's modules, the ISA bridge's place in the $PIR
    table): the host at device 11, the ISA bridge at 12; its other registers are behind ports
    22h/23h (see _stpc_shadow)."""
    return {
        (11, 0): pci_config(0x100E, 0x0564, 0x000000),  # (reports no class)
        (12, 0): pci_config(0x100E, 0x55CC, 0x060100),
    }


def _count(rom: bytes, device: int) -> int:
    """How often the ROM holds an Intel device's ID, in either order of the two words."""
    return rom.count(struct.pack("<HH", 0x8086, device)) + rom.count(
        struct.pack("<HH", device, 0x8086)
    )


def without_own_vga(rom: bytes) -> bytes:
    """A 128 KB image without the VGA BIOS of the board's own chip at E0000h, as with a video
    card: it looks for its chip and, finding none, sets a monochrome mode, so that the setup's
    frame goes to B0000h (WD90C on a WD7600 board, Cirrus Logic on Magnavox's 386SX)."""
    size = rom[2] * 512
    if len(rom) != 0x20000 or rom[:2] != b"\x55\xaa" or size > 0x10000:
        return rom
    return b"\xff" * size + rom[size:]


def _named_devices(rom: bytes) -> dict[tuple[int, int], bytearray]:
    """Configuration spaces of the chipset devices the ROM's code refers to: for Intel at most
    one host bridge and one ISA/LPC bridge (with its IDE function), or a SiS or UMC chipset."""
    if rom.count(struct.pack("<HH", 0x1060, 0x8881)) or rom.count(
        struct.pack("<HH", 0x8881, 0x1060)
    ):
        return _umc_devices(rom)
    for host in SIS_CHIPSETS:
        if rom.count(struct.pack("<HH", 0x1039, host)) or rom.count(
            struct.pack("<HH", host, 0x1039)
        ):
            sis = _sis_devices(host)
            if host == 0x5511 and SIS_6205_AT_13 in rom:
                sis[(0x13, 0)] = pci_config(0x1039, 0x0205, 0x030000)
            return sis
    if rom.count(struct.pack("<HH", 0x1039, 0x0200)):  # the 5597/5598's built-in VGA: some
        return _sis_devices(0x5597)  # AMI builds (PCChips M571) name only it and the 5571
    if all(code in rom for code in SIS_501_BOOT):
        return _sis_devices(0x0406)
    if b"SiS5591 Host" in rom:  # SiS 5591/5595 (PCChips M570): named only in texts; POST
        return _sis_devices(0x5597)  # gets through with the 5597's model (ISA bridge at 1)
    if b"_SIS5571" in rom:  # the 5571 named only in AMI's BIOS ID ("...-007_66_SIS5571-H",
        return _sis_devices(0x5597)  # a544ms11): the 5597 is modelled as a 5571
    found: dict[tuple[int, int], tuple[int, int]] = {}
    for device_id, (dev, fn, cls) in INTEL_PCI.items():
        if rom.count(struct.pack("<HH", 0x8086, device_id)) or rom.count(
            struct.pack("<H", device_id) + b"\x86\x80"
        ):
            found.setdefault((dev, fn), (device_id, cls))
    # a BIOS may look only for its ISA bridge and take the host bridge for granted
    partners = {
        0x7000: 0x7030,
        0x122E: 0x122D,
        0x7110: 0x7190,
        0x2410: 0x7120,
        0x2420: 0x7122,
        0x24D0: 0x2570,
        0x24C0: 0x2560,
        0x0484: 0x04A3,
        0x0482: 0x04A3,
        0x2440: 0x1A30,
    }
    if not found.keys() & {(31, 0), (7, 0), (2, 0)} and _named(rom, 0x8086, 0x2449):
        # only the ICH2's LAN function named (Acer's 815 boards address the ICH2 by number;
        # without it their POST reads FFh as its PM base and resets through CF9h)
        found[(31, 0)] = (0x2440, 0x060100)
        if _named(rom, 0x8086, 0x1132):
            found.setdefault((0, 0), (0x1130, 0x060000))
            found.setdefault((1, 0), (0x1131, 0x060400))
    if found.get((31, 0), (0,))[0] in (0x2410, 0x2420) and _named(rom, 0x8086, 0x2440):
        # the ICH2 named beside the ICH/ICH0 (generic tables): the ICH2's board, and with the
        # 815's graphics (1132h) named an 815 host (Tiga T-815E), also in place
        # of an 810 host that is not named more often than the 815's (Supermicro 370SSE+)
        found[(31, 0)] = (0x2440, 0x060100)
        if _named(rom, 0x8086, 0x1132):
            if _count(rom, 0x1130) >= _count(rom, found.get((0, 0), (0x1130,))[0]):
                found.pop((0, 0), None)
            found.setdefault((0, 0), (0x1130, 0x060000))
            found.setdefault((1, 0), (0x1131, 0x060400))
    if (31, 0) in found:  # an ICH board: PIIX IDs elsewhere in the ROM are generic tables
        for key in [k for k in found if k[0] == 7]:
            del found[key]
        if found.get((0, 0), (0,))[0] not in (
            0x7120,
            0x7122,
            0x7124,
            0x1A30,
            0x2500,
            0x2530,
            0x2560,
            0x2570,
            0x2578,
            0x1130,
        ):
            found.pop((0, 0), None)
        if (
            found[(31, 0)][0] == 0x2440
            and (0, 0) not in found
            and b"RIMM" in rom
            and b"RDRAM" in rom
            and not any(_named(rom, 0x8086, i) for i in (0x1A30, 0x1A31))
        ):  # an 850 board that addresses its host bridge by number (MSI, Gigabyte)
            found[(0, 0)] = (0x2530, 0x060000)
        if found[(31, 0)][0] == 0x24C0 and b"RDRAM Bus Frequency" in rom:
            # an 850E with the ICH4 (Gigabyte GA-8IHXP, whose table of IDs names the 845G)
            found[(0, 0)] = (0x2530, 0x060000)
        if found[(31, 0)][0] in (0x2410, 0x2420) and b"RDRAM at RIMM(s)" in rom:
            # an 820 board (Gigabyte GA-6CXB7: RIMM sockets, and SDRAM ones behind an MTH)
            found[(0, 0)] = (0x2500, 0x060000)
            found[(1, 0)] = (0x250F, 0x060400)
        if found.get((0, 0), (0,))[0] == 0x2530:
            found.setdefault((1, 0), (0x2532, 0x060400))
        for key, value in ICH_FUNCTIONS.get(found[(31, 0)][0], {}).items():
            found.setdefault(key, value)
    via_named = any(_named(rom, 0x1106, i) for i in VIA_SOUTH) or any(
        _named(rom, 0x1022, i) for i in AMD756
    )
    if (
        found.get((7, 1), (0,))[0] == 0x7111
        and found.get((7, 0), (0,))[0] == 0x122E
        and found.get((0, 0), (0,))[0] in (0x7190, 0x7192)
    ):
        # the PIIX's ISA ID beside the PIIX4's IDE on a 440BX board: generic tables (the
        # PIIX's own IDE is 1230h); Intel's RCBIOS14 found no PM function at 7.3, took 0 as its
        # PM base, read port 19h as "power lost" and switched itself off (CMOS 34h)
        del found[(7, 0)]
    if (
        found.get((7, 1), (0,))[0] == 0x7111
        and (7, 0) not in found
        and not (via_named and set(found) <= {(0, 0), (7, 1)})
    ):
        # only the PIIX4's IDE (and power management) named: its ISA function and, through
        # the partners below, a 440BX host (Supermicro S2DG2, a 440GX board whose AMI BIOS
        # addresses host and ISA bridge by number)
        found[(7, 0)] = (0x7110, 0x060100)
    if BX_BOOT_ACCESS in rom and not any(_count(rom, i) for i in (0x7110, 0x7190, 0x71A0)):
        # (another ID found is a stray one in packed code: 8086:122E)
        found = {(7, 0): (0x7110, 0x060100), (7, 1): (0x7111, 0x010180)}
    if found.get((7, 0), (0,))[0] == 0x7110:  # PIIX4: its power management function, which
        found.setdefault((7, 3), (0x7113, 0x068000))  # BIOSes address by number, not by ID
    if set(found) <= {(0, 0), (7, 1)} and via_named and found.get((7, 1), (0x7111,))[0] == 0x7111:
        # (an Intel host alone is a stray ID in a table beside a named VIA south bridge:
        # Gigabyte GA-7ZXC, 8086:122D; or the PIIX4's IDE in an IDE timing table, PCChips
        # M768VMR's VIA board)
        return _via_devices(rom)  # (before the boot block patterns: Zida 5DLX, VIA VT82C586,
        # has UMC's "or eax, 80008000h" in its boot block)
    if not found and all(code in rom for code in SUPERCORE_ACCESS):
        return {
            (0, 0): pci_config(0x1004, 0x0005, 0x060000, 0),
            (1, 0): pci_config(0x1004, 0x0006, 0x060100, 0),
        }
    for code, chipset in BOOT_ACCESS.items() if not found else ():
        if code in rom:
            if chipset in BOOT_CHIPSETS:
                return {
                    (dev, fn): pci_config(0x8086, device_id, cls, rev)
                    for dev, fn, device_id, cls, rev in BOOT_CHIPSETS[str(chipset)]
                }
            return _umc_devices(rom) if isinstance(chipset, str) else _sis_devices(chipset)
    if found.get((2, 0), (0,))[0] in (0x0482, 0x0484) and found.get((0, 0), (0x04A3,))[0] != 0x04A3:
        del found[(2, 0)]  # (Neptune bridges named in another chipset's generic tables)
    if SATURN_SCAN in rom and (2, 0) in found:
        found[(0, 0)] = (0x0483, 0x060000)  # (04A3h is in its generic tables)
    isa = found.get((7, 0)) or found.get((31, 0)) or found.get((2, 0))
    if (0, 0) not in found and isa and isa[0] in partners:
        found[(0, 0)] = (partners[isa[0]], 0x060000)
    if not found:
        return _via_devices(rom)
    devices: dict[tuple[int, int], bytearray] = {}
    for (dev, fn), (device_id, cls) in found.items():
        cfg = bytearray(256)
        cfg[0:4] = struct.pack("<HH", 0x8086, device_id)
        cfg[8:12] = struct.pack("<I", cls << 8 | REVISIONS.get(device_id, 1))
        for reg, (_mask, fixed) in STRAPS.get(device_id, {}).items():
            cfg[reg] = fixed
        cfg[0x4E] = PIIX_XBCS.get(device_id, cfg[0x4E])
        devices[(dev, fn)] = cfg
    for (dev, fn), cfg in devices.items():  # multi-function devices
        if fn == 0 and any(d == dev and f for d, f in devices):
            cfg[0x0E] = 0x80
        if cfg[0x0B] == 0x06 and cfg[0x0A] == 0x04:  # PCI-to-PCI bridge: type 1 header
            cfg[0x0E] |= 0x01
    return devices


DEFAULT_PALETTE = [0, 1, 2, 3, 4, 5, 0x14, 7, 0x38, 0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E, 0x3F]
# VGA DAC defaults for the 64 EGA colors (rgbRGB bits, 6-bit levels)
DEFAULT_DAC = [
    tuple(21 * (2 * (v >> b & 1) + (v >> (b + 3) & 1)) for b in (2, 1, 0)) for v in range(64)
] + [(0, 0, 0)] * 192
COLS, ROWS = 80, 25
KEYS = {
    "down": 0x5000,
    "up": 0x4800,
    "left": 0x4B00,
    "right": 0x4D00,
    "enter": 0x1C0D,
    "esc": 0x011B,
    "pgdn": 0x5100,
    "pgup": 0x4900,
    "tab": 0x0F09,
}
# PIT channel 2 runs while port 61h bit 0 (its gate) is set; BIOSes time a block of DIV
# instructions with it to measure the CPU speed. The time passing is estimated from 486 cycle
# counts of the instructions run, for a 33 MHz CPU.
PIT_TICKS_PER_CYCLE = 1.193182 / 33
# the time stamp counter (_rdtsc): time measured as the PIT model has it, then the board's
# processor clock (Hz) by family; one RDTSC itself is TSC_STEP cycles
TICK_SECONDS = 65536 / 1_193_182
TSC_STEP = 64
PIT2_LATCH_CYCLES = 60  # (about two ticks: what channel 2 has counted at a latch at least)
PREFIXES = {0x26, 0x2E, 0x36, 0x3E, 0x64, 0x65, 0x66, 0x67, 0xF0, 0xF2, 0xF3}


def _letters_in_font(font: bytes, h: int) -> bool:
    """Whether the letters of a font loaded by a program look like the ROM's at all (their
    pixels overlap; a setup's own bold style still does, data in the plane does not)."""
    rom, same, total = FONTS[h], 0, 0
    for c in range(0x41, 0x5B):
        for a, b in zip(font[c * h : c * h + h], rom[c * h : c * h + h]):
            same += (a & b).bit_count()
            total += (a | b).bit_count()
    return same >= 0.25 * total


# PhoenixBIOS 4.0's shadow table names its chipset's registers (index, value to read the RAM,
# to write it, neither, mask): the ALi M1429's at C0000, 13h bit 0 and 14h bits 0-1
M1429_SHADOW = bytes.fromhex("13 01 01 00 01 14 01 03 00 03")


# HP's own chip on Vectras with PhoenixBIOS 4.05: an index at 96h or 496h, the data one above.
# This is its reading routine: mov dx,index port / out dx,al / xchg ah,al / mov dx,data / in al,dx
HP_CHIP = re.compile(rb"\xba(\x96[\x00\x04])\xee\x86\xc4\xba\x97[\x00\x04]\xec")


def _float_read(_uc: Uc, _offset: int, size: int, _user: object) -> int:
    return (1 << 8 * size) - 1  # (no memory there: all bits set)


def _float_write(_uc: Uc, _offset: int, _size: int, _value: int, _user: object) -> None:
    return None


def _has_text(page: bytes | bytearray) -> bool:
    """A text page (character, attribute pairs) shows something: a character other than
    blank, 00h or FFh."""
    return any(c not in (0x00, 0x20, 0xFF) for c in page[0::2])


def _solid_font_filled(font: bytes, h: int) -> bytes:
    """A font whose letters are all one solid block has the VGA ROM's glyphs put in their
    place: a setup that builds its font from a table POST never set up (WinBIOS 94 boards
    whose POST does not end: a778) has the right text, but draws every letter as a block."""
    glyphs = [font[c * h : c * h + h] for c in range(256)]
    block, count = collections.Counter(glyphs).most_common(1)[0]
    if count < 32 or sum(byte == 0xFF for byte in block) < h // 2:
        return font
    rom = FONTS[h]
    return b"".join(rom[c * h : c * h + h] if glyphs[c] == block else glyphs[c] for c in range(256))


UMOV_OPCODES = (b"\x0f\x10", b"\x0f\x11", b"\x0f\x12", b"\x0f\x13")
UMOV_REGS = (
    UC_X86_REG_EAX,
    UC_X86_REG_ECX,
    UC_X86_REG_EDX,
    UC_X86_REG_EBX,
    UC_X86_REG_ESP,
    UC_X86_REG_EBP,
    UC_X86_REG_ESI,
    UC_X86_REG_EDI,
)


class BoardChip(Protocol):
    """A chip a driver puts on the board, answering its I/O ports a byte at a time."""

    def read(self, port: int) -> int: ...

    def write(self, port: int, value: int) -> None: ...


class IdleChip:
    """A chip that is there and not busy: all its registers read 0."""

    def read(self, port: int) -> int:
        return 0

    def write(self, port: int, value: int) -> None:
        pass


class Latches:
    """Registers that read back what was written to them."""

    def __init__(self) -> None:
        self.values: dict[int, int] = {}

    def read(self, port: int) -> int:
        return self.values.get(port, 0)

    def write(self, port: int, value: int) -> None:
        self.values[port] = value


class Stop(Exception):
    pass


GENERAL_REGS = (  # (as an instruction numbers them)
    UC_X86_REG_EAX,
    UC_X86_REG_ECX,
    UC_X86_REG_EDX,
    UC_X86_REG_EBX,
    UC_X86_REG_ESP,
    UC_X86_REG_EBP,
    UC_X86_REG_ESI,
    UC_X86_REG_EDI,
)
SVGA_WINDOW = 0x3F00  # (free in the emulator's video ROM)
SVGA_MODE, SVGA_SIZE = 0x103, (800, 600)  # (not a VGA mode number: 7 bits)
PLANAR_MODES = {0x0D: (320, 200), 0x0E: (640, 200), 0x10: (640, 350), 0x12: (640, 480)}


def _rotate(value: int, count: int) -> int:
    count &= 7
    return (value >> count | value << (8 - count)) & 0xFF


# box-drawing characters by their arms (left, right, up, down) from the cell's middle
BOX_CHARS = {
    (1, 1, 0, 0): 0xC4,
    (0, 0, 1, 1): 0xB3,
    (0, 1, 0, 1): 0xDA,
    (1, 0, 0, 1): 0xBF,
    (0, 1, 1, 0): 0xC0,
    (1, 0, 1, 0): 0xD9,
    (1, 1, 0, 1): 0xC2,
    (1, 1, 1, 0): 0xC1,
    (0, 1, 1, 1): 0xC3,
    (1, 0, 1, 1): 0xB4,
    (1, 1, 1, 1): 0xC5,
}


def _box_char(lines: list[int]) -> int | None:
    """A cell made only of a horizontal line through its middle rows and/or a vertical line
    through its middle columns: the single-line box character with those arms."""
    h = len(lines)
    rows = [y for y in range(h) if lines[y] & 0x81]  # rows reaching the cell's edges
    vertical = 0x18
    if not rows and not any(lines[y] & vertical for y in (0, h - 1)):
        return None
    mid = [y for y in rows if abs(y - h // 2) <= 2]
    if rows and rows != mid:
        return None
    rest = [lines[y] & ~vertical & 0xFF for y in range(h) if y not in mid]
    if any(rest):
        return None
    left = any(lines[y] & 0x80 for y in mid)
    right = any(lines[y] & 0x01 for y in mid)
    up, down = bool(lines[0] & vertical), bool(lines[h - 1] & vertical)
    return BOX_CHARS.get((left, right, up, down))


def _picture_screen(picture: Image.Image) -> Screen:
    """The picture as a screen of 8 x 16 cells with the characters of the VGA's font found in
    them; anything else (frames, icons) is only in the picture."""
    glyphs = {FONTS[16][ch * 16 : ch * 16 + 16]: ch for ch in range(255, 0x1F, -1)}
    screen = Screen(picture.width // 8, picture.height // 16)
    screen.image = picture
    pixels = picture.tobytes()
    line = 3 * picture.width
    for row in range(screen.rows):
        for col in range(screen.cols):
            start = 16 * row * line + 24 * col
            cell = [pixels[at : at + 24] for at in range(start, start + 16 * line, line)]
            back = cell[0][:3]
            if all(part == back * 8 for part in cell):
                continue
            glyph = bytes(
                sum(0x80 >> x for x in range(8) if part[3 * x : 3 * x + 3] != back) for part in cell
            )
            screen.put(col, row, glyphs.get(glyph, 0x20), 0x07)
    return screen


# processor names shown by BIOSes of these hosts (Intel pads the name in front)
CPU_BRANDS = dict.fromkeys(
    (0x2560, 0x2570, 0x2578, 0x2770, 0x2778, 0x29A0), "Intel(R) Pentium(R) 4 CPU 3.00GHz"
)
# boards that take only a Pentium 4 and look its signature up (CPUID 1): a Northwood, family F
# model 2 stepping 7, brand index 9 (Fujitsu-Siemens D1326's Phoenix, 845: Unicorn's own
# signature 306C4h is not in its table, and it searches the table again for good)
P4_SIGNATURE_HOSTS = (0x1A30, 0x2530)
# the Northwood's signature (family Fh, model 2, stepping 7): CPUID 1 and EDX after a
# reset (Dell's PLUS 1.10 keeps DL from the reset in CMOS for its "Processor 0 ID")
P4_SIGNATURE = 0xF27


class Pentium4(NamedTuple):
    """What a Pentium 4 answers: CPUID 1 (EAX, EBX: the brand index in its low byte), CPUID 2 (EAX,
    EDX: the caches), MSR 2Ch (the ratio in bits 24-31, the bus clock's code in 16-18) and the
    clock its time stamp counter runs at."""

    signature: int
    brand: int
    caches: tuple[int, int]
    clock: int
    hertz: int = 2_400_000_000


# the Northwood's cache descriptors: 512 KB L2 (7Bh), 12K-uop trace cache (70h), no L3 (40h),
# 8 KB L1 data (66h), TLBs (5Bh, 50h); its clock: see RDMSR_P4
NORTHWOOD = Pentium4(P4_SIGNATURE, 0x00010809, (0x665B5001, 0x007B7040), 16 << 24 | 16)
# a Prescott for socket 775: 16 KB L1 data (60h), 1 MB L2 (7Ch), 15 times a 200 MHz bus
PRESCOTT = Pentium4(0xF49, 0x00010800, (0x605B5001, 0x007C7040), 15 << 24 | 2 << 16, 3_000_000_000)
CPU_BRANDS[0x1A30] = CPU_BRANDS[0x2530] = "Intel(R) Pentium(R) 4 CPU 2.00GHz"
# other makers' Pentium 4 host bridges (VIA P4X266, P4M266, P4X400, PT880, PM880; SiS 645 to
# 661): their POST names the processor by its brand string, Unicorn's "Intel Core Processor"
CPU_BRANDS.update(
    dict.fromkeys(
        (0x3128, 0x3148, 0x3168, 0x3258, 0x3259)  # (VIA)
        + (0x0645, 0x0646, 0x0648, 0x0650, 0x0651, 0x0655, 0x0661),  # (SiS)
        "Intel(R) Pentium(R) 4 CPU 2.00GHz",
    )
)
KBC_REPLIES = (0xFA, 0xAA)  # acknowledge, self-test passed
# An interrupt the emulator delivers is entered through a stub written for it into the BIOS
# data area's inter-application communication area (0000:04F0-04FF, which no BIOS uses): the
# CPU itself pushes FLAGS, CS and IP and jumps to the handler, since the stack's hidden base
# may differ from SS * 16 (SS still holding a protected-mode selector's base after POST went
# back to real mode, Award 386), which only the CPU knows.
DELIVER_STUB_AT = 0x4F0
IDLE_LOOKS = 10  # looks at the empty key buffer before a paced key is pressed
RDMSR_RATIO = bytes.fromhex("66B92A0000000F32")  # mov ecx,2Ah / rdmsr
# an ICH's LPC registers that its battery keeps over a hard reset: GEN_PMCON_3 and the
# processor clock straps in GEN_STS
ICH_RTC_WELL = (0xA4, 0xD5)
BOOT_SUM_HALT = re.compile(
    rb"\x66\x2E\x03\x44\xFC\xE2.\x75\xFE", re.S
)  # add eax,cs:[si-4] / loop / jne $
# (low byte AAh, bits nobody looks at: the bytes' sum stays the same, as POST may check the
# ROM's sum only afterwards)
RDMSR_RATIO_PATCH = bytes.fromhex("66B8AA00C0036699")
# "mov ecx,2Ch / rdmsr / shr eax,24 / cmp al,bl / je": a Pentium 4's ratio compared with the one
# wanted, else written to MSR 2Dh and the board reset (Intel D845WR's POST; the emulated CPU
# never reports the new ratio): the compare becomes "cmp al,al"
P4_RATIO_CMP = bytes.fromhex("66B92C0000000F3266C1E81838D874")
# "xor ecx,ecx / mov cl,2Ch / rdmsr / test eax,100000h / jne": AMI's variant, which takes bit 20
# for a ratio it may not change (sp30221 resets until the ratio is the one its jumpers give):
# the jne becomes a jmp
P4_RATIO_FIXED = bytes.fromhex("6633C9B12C0F3266A90000100075")
# "mov dx,0F000h / in ax,dx / or ax,20h": the boot block of AMI's 12/15/93 core on an Intel
# board (s76bios) sets bit 5 of port F000h, the flash's address line A16, and jumps to the
# reset vector: the two 64 KB halves of its 128 KB trade places at E0000/F0000 (_a16_switch)
A16_SWITCH = bytes.fromhex("BA00F0ED0D2000")
# PhoenixBIOS 4.0's shadow table for a Reliance host: E0000 and F0000, 64 KB each, in register
# 73h: read-only 0Ah/A0h, read/write 0Fh/F0h, off 0
CHAMPION_SHADOW = re.compile(
    rb"(?s)\x00\xe0\x40\x00\x02..\x73\x0a\x0f\x00\x0f.{4}\x00\xf0\x40\x00\x02..\x73\xa0\xf0\x00\xf0"
)

# "in al,92h / test al,80h / jz": waits for bit 7 of port 92h
PORT92_WAIT = bytes.fromhex("e492a88074fa")

# "mov al,5 / out F9h,al / mov al,FFh / out 80h,al / hlt": Inside Technology's 686LCD-S has a
# logic chip at ports F0h-FFh. F9h selects the 32 KB page of the flash at E8000h (5: the normal
# mapping). F0h <- 31h sets the CPU's multiplier (FEh): the chip resets the CPU once it halts;
# F1h bit 0 then keeps POST from doing so again
LOGIC_CHIP_F0 = bytes.fromhex("b005e6f9b0ffe680f4")
# "mov al,14h / out 23h,al / (call: delay) / mov al,9 / out 23h,al": the key, written to index
# FFh of 22h/23h, of an unidentified 486 chipset (Acer's 486-v6-bios); its shadow RAM: _key_shadow
KEY_1409 = re.compile(rb"\xB0\x14\xE6\x23\xE8..\xB0\x09\xE6\x23", re.DOTALL)
# the ESC's (82374EB) high byte of a DMA channel's count: port -> controller, count register
ESC_DMA_COUNTS = {0x401 + 2 * i: (0, 1 + 2 * i) for i in range(4)}
ESC_DMA_COUNTS |= {0x4C6 + 4 * i: (1, 3 + 2 * i) for i in range(3)}
# Acer's 430HX board with EISA slots: its boot block opens the ESC's (82374EB) registers behind
# 22h/23h (02h <- 0Fh) and has it select the flash for E0000-FFFFF (42h <- 1Fh), see _esc_flash
ESC_FLASH = bytes.fromhex("b002e622b00fe623b042e622b01fe623")
# "in al,E0h / (two jcxz) / and al,FEh / out E0h,al": a latch that switches the shadow RAM
# (see _e0_shadow)
E0_SHADOW = bytes.fromhex("e4e0e300e30024fee6e0")
# "mov bl,B3h / jmp +2 / mov bl,BBh": the keyboard controller's commands that set its output
# line P13 low and high; on Supermicro's boards it selects the flash half (see _kbc_half)
KBC_HALF = bytes.fromhex("b3b3eb02b3bb")
# "in al,94h / and al,F7h": shows the lower half of the flash chip (see _flash_half)
FLASH_HALF = bytes.fromhex("e49424f7")

# Phoenix on a VLSI SCAMP: from its table of the sizes found in banks 0 to 3 (2 bits each),
# the memory configuration for them and the memory's size in 64 KB
SCAMP_BANKS = bytes.fromhex("0f090001300a8000f00b0001")

# POST looks for its host bridge, a 82424TX/ZX of Intel's 420 chipset "Saturn", through PCI
# mechanism #2: "in ax,dx / cmp ax,0483h" (Intel M4PE)
SATURN_SCAN = bytes.fromhex("ED3D8304")
# Intel's 486 board with an attribute RAM (403E): a byte for each 32 KB of the 256 MB address
# space (bits 3-6 the half and number of its memory bank). While 0C01h bits 0-1 are 1 a write to
# memory stores the byte of 0C0Dh for its address, while they are 3 it fetches it. From POST's
# test of it, "mov dx,0C0Dh / xchg al,cl / out dx,al / xchg al,cl / mov [ebx],cl"
ATTRIBUTE_RAM = bytes.fromhex("BA0D0C86C8EE86C867880B")
# ALR's Evolution IV (EISA, its own chipset at 0C00h-0C4Fh): register 0C30h bit 0 opens A20,
# "mov dx,0C30h / in al,dx / or al,1 / out dx,al"
ALR_A20 = bytes.fromhex("5052BA300CEC0C01EE5A58F8C3")
# Phoenix's access to a register of a VLSI VL82C48x: "out FBh,al / out ECh,al / xchg al,ah /
# in al,EDh / xchg al,ah / out F9h,al" (FBh opens and F9h closes the registers)
VL48X_ACCESS = bytes.fromhex("E6FBE6EC86E0E4ED86E0E6F9")
# IBM's own BIOS (PS/1 2133A): "out ECh,al / out 4Fh,al / in al,EDh / out 4Fh,al / and al,C0h /
# or al,9 / out EDh,al" (4Fh is its delay port), the first register POST sets
VL48X_IBM = bytes.fromhex("E6ECE64FE4EDE64F24C00C09E6ED")
# IBM's own BIOS (Aptiva 2144): its table for the shadow RAM of F0000 in register FC2Fh (port,
# bits kept, bits set, mode): off, written, read, both
IBM_FC2F = bytes.fromhex("2FFC00402FFE02412FFD01422FFF0343")
# "mov ax,E000h / mov es,ax / mov ds,ax / xor di,di / xor si,si / mov cx,8000h / rep movsw": POST
# copies E0000 onto itself into the shadow RAM (VLSI's 486 chips, CompuAdd LP486MS)
E000_COPY = bytes.fromhex("B800E08EC08ED833FF33F6B90080F3A5")
# HP Vectra VL series 3: port 98h bits 0-1 turn over the flash's address lines A16 and A17,
# "in al,98h / and al,F8h / or al,82h / out 98h,al". POST reads its setup and other modules at
# FFFF0000h, where it shows one 64 KB bank of the 256 KB after the other
VECTRA_BANKS = bytes.fromhex("e49824f80c82e698")
# Phoenix's BCPCHP block naming a chipset's ports: an OPTi's 22h and 24h, used as 8022h and
# 8024h (the chip does not decode A15)
OPTI_ALIAS = bytes.fromhex("22802480")
# Phoenix boot blocks that read the board's jumpers at port 78h: with bit 7 (CompuAdd LP486MS) or
# bit 5 (Packard Bell PB430) set they wait for a recovery diskette for ever
RECOVERY_JUMPER = (
    bytes.fromhex("E478A8807503E9"),
    bytes.fromhex("E478A8207407C606100401"),
    bytes.fromhex("E478A8807417B49B"),
)

# PhoenixBIOS on a SiS 96x south bridge (Fujitsu Siemens D1875), from its boot block: writes the
# ACPI base F000h to registers 74h and 75h of the LPC bridge at 0:2.0
SIS_PHOENIX = bytes.fromhex("b90200bb00f08afbb374")

# a server's name in PhoenixBIOS 4.0's multiprocessor table: Micron's own chipset
SAMURAI = b"MICRON  SAMURAI"
# Siemens Nixdorf's flash of 256 or 512 KB, of which the CPU sees one bank of 128 KB: the boot
# block is in the last one and jumps to the reset vector of the BIOS's bank after switching with
# the output pins of a chip at ports 26h/27h ("mov al,5 / out 26h,al / mov al,0 / mov dx,27h",
# bit 5: A17) or of a PCI device ("mov eax,8000xx00h / mov al,44h / ...": register 45h bits 3-4:
# A17 and A18), see _flash_pins
FLASH_BANK_PORT = bytes.fromhex("B005E626B000BA2700")
FLASH_BANK_PCI = re.compile(rb"\x66\xb8\x00([\x00-\xff])\x00\x80\xb0\x44\xba\xf8\x0c\x66\xef")
# "mov ecx,2Ch / rdmsr" (EBC_FREQUENCY_ID) where the emulator plays a Northwood
# (cpu_p4_signature): "mov eax,10000000h / cdq", ratio 16 at a 100 MHz bus (code 0), a
# 1.6 GHz Pentium 4 (Dell's PLUS 1.10 multiplies the two for its clock line: 0 MHz). The low
# word is the range of ratios as Fujitsu Siemens' D1875 reads it: AL the highest, AH how far down
# it goes, 0 for a locked CPU. With AL = 0 its setup counted below its list of clocks and filled
# its own code. It then wants the same ratio, AL and AH, in register 2Dh, or sets it and resets
RDMSR_P4 = bytes.fromhex("66B92C0000000F32")
RDMSR_P4_PATCH = bytes.fromhex("66B8") + NORTHWOOD.clock.to_bytes(4, "little") + b"\x66\x99"
RDMSR_P4_RATIO = bytes.fromhex("66B92D0000000F32")
RDMSR_P4_RATIO_PATCH = bytes.fromhex("66B8101000006699")  # "mov eax,1010h / cdq"
# "mov ecx,C001001Ah / rdmsr / or eax,eax / je" (an Athlon's TOP_MEM, which the boot block writes
# after sizing the DRAM; the emulated CPU does not keep it: k71117 beeps "no memory" for the 0 it
# reads back): the first two become "mov eax,<end of memory> / cdq". Only where 0 is an error:
# others make an MTRR mask of it, which 0 does not hurt
RDMSR_TOP_MEM = bytes.fromhex("66B91A0001C00F32660BC00F84")
# "cmp byte es:[802Fh],1 / jne $-8": Intel's POST waits for its SMM handler (raised through the
# local APIC, ICR delivery mode SMI) to set a flag; there is no SMM here, the wait is left out
# AMI's test of extended memory, a 64 KB block at a time (BX = 4000h dwords), twice: "movzx
# ecx,bx / mov edi,esi / rep stosd / movzx ecx,bx / mov edi,esi / repe scasd". With BH for BX
# the first 256 bytes of a block are tested: a 64 MB count took a minute here
RAM_TEST = bytes.fromhex("660FB7CB668BFEF36766AB660FB7CB668BFEF36766AF")
RAM_TEST_PATCH = RAM_TEST.replace(b"\x0f\xb7\xcb", b"\x0f\xb6\xcf")
# "push cx / xor cx,cx / loop $ / pop cx / ret": a delay of 65536 rounds, four of them for each
# byte on AMI MegaPlex's I2C bus (its health monitor); left out
LONG_DELAY = bytes.fromhex("5133C9E2FE59C3")
# "mov cx,[00EAh] / xchg bx,bx (3x) / nop / loop $ / pop cx / pop ds / ret": the delay of 0.1 ms on
# the PowerEdge 2500, with the count that POST has measured against the timer; its waits (0.5 s
# before and after the keyboard's reset, 1 s for the disks) took three minutes here; left out
DELL_DELAY = bytes.fromhex("8B0EEA0087DB87DB87DB90E2FE591FC3")
# "rep stosd es:[edi]" in 16-bit code: how a PowerEdge clears its RAM (see _finish_clear)
CLEAR_RAM = bytes.fromhex("F36667AB")
# "in al,42h / in al,42h / cmp al,ah / je / mov ah,al / loop": how long PhoenixBIOS's error beep
# sounds, 24000 changes of the counter's high byte (half a minute here); cut short
BEEP_WAIT = bytes.fromhex("E442E44238E074F88AE0E2F4")
SMI_CX_WAIT = bytes.fromhex("F7D1E304F7D1EBF8")  # (see the software SMI in _out)
SMI_FLAG_WAIT = bytes.fromhex("26803E2F800175F8")
# "push E000h / pop ds / call <sum> / or eax,eax": an AMI boot block's dword sum of its ROM,
# run from its copy in RAM after POST code D6h; not 0, it goes to diskette recovery (6610: an
# image changed after it was built). The copy's or becomes xor: the sum passes
ROM_SUM_CHECK = re.compile(rb"\x68\x00\xe0\x1f\xe8[\x04\x05]\x00\x66\x0b\xc0")
# PhoenixBIOS 4.0's CPU table search ("mov si,<table> / cmp si,<end> / jae / cmp cs:[si+2],al /
# je found / add si,7 / jmp / mov ax,45h / jmp back"): the type code POST put in CMOS for the
# emulated CPU (Unicorn's 306C4h) is in no entry, and neither is its fallback 45h, so it
# searched for good (881032j, 881avio, Fujitsu FMV 2.03). In memory, once unpacked, the
# fallback becomes "mov si,<table> / nop / nop": the first entry
PHOENIX_CPU_SEARCH = re.compile(
    rb"\xbe(..)\x81\xfe..\x73\x0b\x2e\x38\x44\x02\x74\x0a\x83\xc6\x07\xeb\xef\xb8\x45\x00\xeb\xe7",
    re.S,
)
# "test byte es:[edi],1 (or 2; AH: PowerEdge 1600SC) / je done / cmp dword es:[esi],0 / jne
# $-15": Dell's Phoenix 1.10 moves SMBASE through an SMI to itself and waits for the handler to
# clear a flag in SMRAM (or for the APIC timer at FEE00390h to run out, which it takes for a
# failure): the je becomes a jmp (Dimension 3000)
DELL_SMI_WAIT = re.compile(
    rb"\x26\x67(?:\xf6\x07[\x01\x02]|\x84\x27)(\x74).\x66\x26\x67\x83\x3e\x00\x75[\xf1\xf2]", re.S
)
DELL_MARK = b"DELLXBIOS"
DELL_SERVER = b"Dell System PowerEdge"  # (the header of the boot block; see dell_server)
# the largest DRAM type of a SiS 530 (0Bh: 13 rows, 10 columns, 4 internal banks) and 630 (0Fh)
# -> the address lines that a 16 MB DIMM (type 4: 11 rows, 9 columns, 2 banks) leaves unused, as
# in the tables of Acer's POST (ea72c0r0, ec41e0)
SIS_UNUSED_LINES = {0x0B: (12, 14, 26, 27), 0x0F: (24, 26, 27, 28, 29)}
# "lock xchg [00B2h],al / cmp al,5Ah / jne $-7" with DS = 0040h (flashm9c: 00B1h): Acer's POST
# waits so for its SMM handler after an SMI through the local APIC, with which it moves SMBASE.
# From here on SMIs are real (_smm_switch): it calls services of that handler later. PhoenixBIOS
# on Fujitsu Siemens D1875 waits with "mov [esi],edx / jp $": the handler clears the parity flag
# in the saved state
ACER_SMI_WAIT = bytes.fromhex("F08606B2003C5A75F7")
ACER_SMI_WAITS = (ACER_SMI_WAIT, bytes.fromhex("F08606B1003C5A75F7"))
PHOENIX_SMI_WAIT = bytes.fromhex("676689167AFE")
# the state save area of an Intel CPU in SMM, offsets from SMBASE + 8000h
SMM_SAVED = {
    UC_X86_REG_CR0: 0x7FFC,
    x86_const.UC_X86_REG_CR3: 0x7FF8,
    UC_X86_REG_EFLAGS: 0x7FF4,
    UC_X86_REG_EIP: 0x7FF0,
    UC_X86_REG_EDI: 0x7FEC,
    UC_X86_REG_ESI: 0x7FE8,
    UC_X86_REG_EBP: 0x7FE4,
    UC_X86_REG_ESP: 0x7FE0,
    UC_X86_REG_EBX: 0x7FDC,
    UC_X86_REG_EDX: 0x7FD8,
    UC_X86_REG_ECX: 0x7FD4,
    UC_X86_REG_EAX: 0x7FD0,
    x86_const.UC_X86_REG_GS: 0x7FBC,
    x86_const.UC_X86_REG_FS: 0x7FB8,
    UC_X86_REG_DS: 0x7FB4,
    UC_X86_REG_SS: 0x7FB0,
    UC_X86_REG_CS: 0x7FAC,
    UC_X86_REG_ES: 0x7FA8,
}
SMM_REVISION, SMM_BASE = 0x7EFC, 0x7EF8  # (bit 17 of the revision: SMBASE can be moved)
# a Pentium 4's area is laid out the same; revision 30004h adds the I/O instruction that raised
# the SMI: bit 0 there is one, bits 3-1 its size, 7-4 its kind (0 OUT DX, 8 OUT imm8), 31-16 port
SMM_IO_STATE = 0x7FA4
GOOD_GRID = 0.25  # share of cells recognised exactly on the grid of earlier screens


# a plane byte as 8 pixels holding its bits in the plane's place (bit 7 leftmost)
SPREAD = [
    [bytes((b >> (7 - x) & 1) << bit for x in range(8)) for b in range(256)] for bit in range(4)
]


def _cell_bits(planes: Sequence[bytes | bytearray], col: int, row: int, h: int) -> bytes:
    """The pixels of a 640-pixel-wide planar screen's text cell (8 x h, rows of h pixels)
    that are not in its most common color."""
    lines: list[list[int]] = []
    counts: collections.Counter[int] = collections.Counter()
    for y in range(h):
        o = (row * h + y) * 80 + col
        b = [p[o] for p in planes]
        line = [
            (b[0] >> 7 - x & 1)
            | (b[1] >> 7 - x & 1) << 1
            | (b[2] >> 7 - x & 1) << 2
            | (b[3] >> 7 - x & 1) << 3
            for x in range(8)
        ]
        lines.append(line)
        counts.update(line)
    bg = counts.most_common(1)[0][0]
    return bytes(sum((c != bg) << 7 - x for x, c in enumerate(line)) for line in lines)


def _font_score(
    base: int, found: dict[bytes, list[int]], src: int, cells: collections.Counter[bytes]
) -> int:
    """How many cells a font starting at base turns into letters and digits (weighted
    by how often each cell occurs; lower case counts most)."""
    total = 0
    for c, positions in found.items():
        for i in positions:
            if (i - base) % src == 0:
                ch = (i - base) // src
                if 0x61 <= ch <= 0x7A:
                    total += 3 * cells[c]
                elif 0x41 <= ch <= 0x5A or 0x30 <= ch <= 0x39:
                    total += 2 * cells[c]
                break
    return total


def guess_graphics_font(
    planes: Sequence[bytes | bytearray], data: bytes, heights: Sequence[int] = (14, 15, 16)
) -> tuple[bytes, int] | None:
    """The font a POST or setup drew its text with in 640x480 graphics (Gigabyte's AMI POST
    screens), found in the ROM's data without knowing the text: each cell's pixels are looked
    up in the data, the font's start is where most of them agree, and of the starts that
    differ by whole characters the one that turns most cells into letters and digits. AMI's
    graphics POST and setup may draw a font a pixel to the right and a line lower than its
    cells (MSI MS-6117, Zida ZX98: 8x14 glyphs in 16-line cells), so such layouts are tried
    too, with the bundled VGA fonts as well; the candidate that matches most cells exactly
    is taken."""
    cell_sets: dict[int, collections.Counter[bytes]] = {}

    def cells_of(h: int) -> collections.Counter[bytes]:
        if h not in cell_sets:
            cells: collections.Counter[bytes] = collections.Counter()
            for row in range(480 // h):
                for col in range(80):
                    m = _cell_bits(planes, col, row, h)
                    if sum(bin(b).count("1") for b in m) > 6:
                        cells[m] += 1
            cell_sets[h] = cells
        return cell_sets[h]

    def placed(glyphs: bytes, src: int, h: int, top: int, shift: int) -> bytes:
        """A font of src-line glyphs as drawn in h-line cells: top lines down, shifted right."""
        return b"".join(
            bytes(top)
            + bytes(b >> shift for b in glyphs[c * src : (c + 1) * src])
            + bytes(h - src - top)
            for c in range(256)
        )

    layouts = [(h, h, 0, 0) for h in heights]  # (cell height, glyph height, top, shift)
    layouts += [
        (h, src, top, shift)
        for h in heights
        for src in (14, 15, 16)
        if src <= h
        for top in range(h - src + 1)
        for shift in (0, 1)
        if (top, shift) != (0, 0)
    ]
    candidates: list[tuple[bytes, int]] = []
    for h, src, top, shift in layouts:
        cells = cells_of(h)
        if not cells:
            continue
        found: dict[bytes, list[int]] = {}
        for c, _ in cells.most_common(300):  # (a screen of graphics has thousands of cells)
            if any(c[:top]) or any(c[top + src :]) or shift and any(b & 1 for b in c):
                continue
            glyph = bytes(b << shift & 0xFF for b in c[top : top + src])
            positions: list[int] = []
            i = data.find(glyph)
            while i >= 0 and len(positions) < 20:
                positions.append(i)
                i = data.find(glyph, i + 1)
            found[c] = positions
        votes: collections.Counter[int] = collections.Counter()
        for positions in found.values():
            for i in positions:
                for ch in range(0x21, 0x7F):
                    votes[i - ch * src] += 1
        if not votes:
            continue
        base0, n = votes.most_common(1)[0]
        if n < 20:
            continue

        score = functools.partial(_font_score, found=found, src=src, cells=cells)
        base = max((base0 + src * k for k in range(-0x7F, 0x7F) if base0 + src * k >= 0), key=score)
        glyphs = data[base : base + 256 * src].ljust(256 * src, bytes(1))
        candidates.append((placed(glyphs, src, h, top, shift), h))
    for h, src, top, shift in layouts:  # the bundled VGA fonts in the same layouts
        if src in FONTS:
            candidates.append((placed(FONTS[src], src, h, top, shift), h))

    def exact(font: bytes, h: int) -> int:
        glyphs = {font[c * h : (c + 1) * h] for c in range(0x21, 0x7F)}
        return sum(n for cell, n in cells_of(h).items() if cell in glyphs)

    matched, font, h = max(
        ((exact(f, h), f, h) for f, h in candidates), key=lambda x: x[0], default=(0, b"", 0)
    )
    # (a screen with little text, a full-screen logo: no guess, so that a later screen is
    # looked at again - Zida BXi98)
    return (font, h) if matched >= 40 else None


def _planes_image(
    planes: Sequence[bytes | bytearray], palette: list, width: int, height: int
) -> Any:
    """16-color planes as a picture (the default EGA colors if the palette is all black)."""
    if not any(any(c) for c in palette):
        palette = [tuple(v * 255 // 63 for v in DEFAULT_DAC[p]) for p in DEFAULT_PALETTE]
    size = width // 8 * height
    data = 0
    for plane, spread in zip(planes, SPREAD):  # each plane's bits as one bit of 8 pixels
        data |= int.from_bytes(b"".join([spread[b] for b in plane[:size]]), "big")
    img = Image.frombytes("P", (width, height), data.to_bytes(width * height, "big"))
    img.putpalette([c for rgb in palette for c in rgb] + [0] * (768 - 48))
    return img.convert("RGB")


def _glyph_table(font: bytes, height: int) -> tuple[dict[int, int], list[int]]:
    """Exact lookup (glyph bitmap as an integer -> character) and the list for near matches;
    the first character wins (e.g. space before NUL and FFh)."""
    exact: dict[int, int] = {}
    glyphs: list[int] = []
    for ch in range(256):
        bits = int.from_bytes(font[ch * height : ch * height + height], "big")
        glyphs.append(bits)
        if ch in (0, 0xFF):
            continue
        exact.setdefault(bits, ch)
    return exact, glyphs


def _flush_tb(uc: Uc) -> None:
    """Drops the code Unicorn has translated (a method it adds at run time, which mypy
    does not see)."""
    uc.ctl_flush_tb()  # type: ignore[attr-defined]


# Each time a run stops at its time limit, for whoever asked (bios_setup_screens): that limit
# is on the clock, so how far a run gets depends on how busy the machine is
time_limits_hit: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "time_limits_hit", default=None
)


class FirmwareHub:
    """The command cycles of SST's 49LF004A (data sheet S71161; mapped below 4 GB): AAh to 5555h
    and 55h to 2AAAh, then a command to 5555h. 90h shows its maker and type (F0h: the contents
    again), A0h and a byte program one, 80h, the two cycles again and 30h or 50h erase a 4 KB
    sector or a 64 KB block. Anything else it ignores."""

    ID = b"\xbf\x60"

    def __init__(self) -> None:
        self.cycles = b""
        self.hidden: tuple[int, bytes] | None = None  # what the ID covers

    def write(self, uc: Uc, addr: int, value: int) -> None:
        cycles, self.cycles = self.cycles, b""
        if cycles.endswith(b"\xaa\x55\xa0"):
            uc.mem_write(addr, bytes([uc.mem_read(addr, 1)[0] & value]))
        elif cycles == b"\xaa\x55\x80\xaa\x55" and value in (0x30, 0x50):
            size = 0x1000 if value == 0x30 else 0x10000
            uc.mem_write(addr & -size, b"\xff" * size)
        elif (addr & 0x7FFF, value) in ((0x5555, 0xAA), (0x2AAA, 0x55)):
            self.cycles = cycles + bytes([value])
        elif value in (0x80, 0xA0) and cycles == b"\xaa\x55":
            self.cycles = cycles + bytes([value])
        elif value == 0x90 and cycles == b"\xaa\x55" and self.hidden is None:
            start = addr & ~0x7FFF
            self.hidden = start, bytes(uc.mem_read(start, len(self.ID)))
            uc.mem_write(start, self.ID)
        elif value == 0xF0 and self.hidden is not None:
            uc.mem_write(*self.hidden)
            self.hidden = None


class BiosEmulator:
    # (attributes first set to None or to an empty container in __init__)
    post_codes_seen: set[int]
    smbus_base: int | None
    sio_regs: dict[tuple, int]
    crtc: dict[int, list[Any]]  # port -> [index, registers]
    cpu_brand: str | None
    smbus_devices: dict[int, bytearray]
    vga_card_rom: bytes | None
    kbc_queue: list[int]
    fdc_cmd: list[int]
    fdc_results: list[int]
    fdc_st0: int | None
    graphics_font: tuple[bytes, int] | None
    graphics_grid: tuple[int, int, int] | None
    pit0_mode: int | None
    pit0_latch: int | None
    pit1_latch: int | None
    pit2_latch: int | None
    pit2_mode: int | None
    pit_hook: int | None
    block_cycles: dict[tuple[int, int], int]
    div_sites: set[int]
    div_new: list[int]
    div_guard: int | None
    wanted_hooks: set[str]
    retired_hooks: list[int]
    aux_hook: int | None
    ali_alias_hook: int | None
    dram_hook: int | None
    dram_saved: bytes | None
    dram_hidden: int  # the end of the memory that _dram_row0 hides
    pit0_status: int | None
    row_hook: int | None
    attribute_hook: int | None
    alias_writes: dict[int, int]
    shadow_before: list[bool] | None
    prefetched: tuple[int, bytes, bytes] | None
    hw_keys: list[int]
    irq_hook: int | None
    intel_flash_shown: int | None  # where the chip shows a register instead of its contents

    def __init__(
        self,
        rom: bytes,
        keys: list[int] | None = None,
        cmos: bytes | None = None,
        max_instructions: int = 30_000_000,
        timer_irq: bool = False,
        hints: bytes = b"",
        ram_mb: int = 16,
        host_id: int = 0,
        devices: dict[tuple[int, int], bytearray] | None = None,
    ):
        # timer_irq: raise IRQ 0 every TIMER_SLICE instructions (POST tests that wait for it).
        # Off by default: restarting the emulation loses hidden segment state (unreal mode),
        # which breaks some memory tests. timer_slice: those instructions (a shorter tick for
        # a POST whose handler waits for the next tick in a short loop: AMI's 1987-88 PIC test)
        self.timer_irq, self.timer_slice = timer_irq, TIMER_SLICE
        self.tick_waits: set[int] = set()  # the loops _tick_wait found
        rom = _boot_sum_skipped(rom)
        full_rom = rom[-0x100000:]  # the whole flash chip is seen at the top of the 4 GB space
        # a BIOS of 1996 or later by its date at F000:FFF5 ("mm/dd/yy"): 20h written to CMOS
        # 32h is its century (Mylex's of 1992-93 write 20h there and show "Year 19xx")
        stamp = re.fullmatch(rb"\d\d/\d\d/(\d\d)", rom[-11:-3])
        self.late_bios = stamp is not None and not 50 <= int(stamp.group(1)) < 96
        # hints: unpacked modules of a compressed BIOS, searched for its chipset's PCI IDs
        # (devices: a driver that knows the chipset of a ROM without PCI IDs gives them itself)
        self.pci_devices = _pci_devices(rom + hints) if devices is None else devices
        if host_id and (0, 0) not in self.pci_devices:
            # (a BIOS whose packed code hides its chipset's IDs: without a host bridge its
            # memory boundaries read FFh, about 2 GB to clear: Dell WorkStation 400)
            host_cfg = bytearray(256)
            host_cfg[0:4] = struct.pack("<HH", 0x8086, host_id)
            host_cfg[8:12] = struct.pack("<I", 0x060000 << 8 | 1)
            self.pci_devices[(0, 0)] = host_cfg
        # code in the unpacked modules that reads the CPU's bus ratio from an MSR, which the
        # emulated CPU leaves 0 (and the BIOS divides by it): patched where it lands in memory
        self.msr_patches = (
            (hints + rom).count(RDMSR_RATIO) > 0
            or RDMSR_TOP_MEM in hints + rom
            or P4_RATIO_CMP in hints + rom
            or P4_RATIO_FIXED in hints + rom
            or SMI_FLAG_WAIT in hints + rom
            or RAM_TEST in hints + rom
        )
        self.stpc = STPC_TABLE in rom
        self.msr_patches = self.msr_patches or self.stpc  # (CPUID_TEST)
        self.rom_sum_check = ROM_SUM_CHECK.search(rom) is not None  # (see _pass_rom_sum)
        self.phoenix_rom = b"Phoenix" in rom  # (see _phoenix_cpu_search)
        self.post_codes_seen = set()  # memory is searched once per POST code, not per write
        # SMBus host controller (ICH/PIIX4 registers) with a DIMM's SPD EEPROM at address 50h
        self.smbus_base, self.smbus, self.smbus_busy = None, bytearray(16), 0
        self.smbus_block_left = -1  # bytes of a block write still to send (-1: none running)
        self.smbus_block_polls = 0  # status reads while the last BYTE_DONE waits (_in)
        # a Super I/O's configuration registers behind index/data ports 2Eh/2Fh and 4Eh/4Fh:
        # what was written reads back (registers 30h and up per logical device, register 07h);
        # the rest reads FFh as before (no chip found). Fujitsu-Siemens D1326's Phoenix clears
        # bit 5 of logical device 7's register F0h and waits until it reads clear.
        self.sio_index, self.sio_regs = {0x2E: 0, 0x4E: 0, 0x3F0: 0}, {}
        # ALi's Super I/O at 3F0h/3F1h, opened by 51h 23h and closed by BBh (Aladdin V boards:
        # Gateway 0AAQM022 and MSI A5189 read the parallel port's DMA, 74h, before they set
        # it, and take a register reading FFh for DMA channel 255: their copy of its settings
        # then runs over 60 KB of DIM's data). Registers not written read 00h, 74h 04h (none).
        # SMSC's the same way, opened by 55h and closed by AAh (Gateway 0AAES054, 430TX: with
        # FFh its POST builds a device's resources from a table entry of 16, copies 4 KB
        # over its Plug and Play data and then reads a card's resources at port 0BE9h forever)
        self.ali_sio_key, self.ali_sio_open, self.sio_3f0_close = 0, False, 0xBB
        # Tulip's EISA system board (_eisa_shadow): 0CA1h once written, the flash banks, the
        # clock its management controller's bits come with (EC00h bit 5)
        self.eisa_ca1: int | None = None
        self.eisa_banks: tuple[bytes, bytes] | None = None
        self.eisa_clock = 0
        self.ite_monitor = 0  # an ITE environment controller's base (_ite_monitor_base)
        self.ec_index: int | None = None  # the index written to ECh (_e000_rom)
        self.ec_seen = False  # (ever: a VLSI SCAMP or the like)
        # register 4 through ECh/EDh reads back (VLSI SCAMP style: Dell 325SX's POST, m27c1001,
        # steps its memory configuration, bits 0-3, by reading it back: D, 1, 5, 9; reading FFh
        # it never reached 9 and sized the memory for ever). Only 4: with 3, 5 and 13h read
        # back too the Commodore PC 50 counted 32 MB on its board instead of 1 MB
        self.ec_regs: dict[int, int] = {}
        # VLSI VL82C480: its cache control register reads back as well
        self.ibm_vl48x = VL48X_IBM in full_rom
        self.vl82c480 = b"82C480" in rom or self.ibm_vl48x
        if self.vl82c480:
            self.ec_regs[0x19] = 0
        self.vl48x_shadow = VL48X_ACCESS in full_rom or self.ibm_vl48x
        if self.vl48x_shadow:  # (values after a reset as in 86Box's vl82c480.c)
            self.ec_regs = dict.fromkeys((*range(0x01, 0x1A), *range(0x20, 0x25)), 0)
            self.ec_regs |= {0x00: 0x90, 0x01: 0xFF, 0x02: 0x8A, 0x03: 0x88, 0x06: 0x1B, 0x08: 0x38}
        # the registers at FC20h of the chipset with IBM_FC2F, by port and index (_fc_shadow)
        self.fc_regs: dict[tuple[int, int], int] | None = {} if IBM_FC2F in full_rom else None
        # VLSI SCAMP: the memory configuration (register 3 bits 0-3), as POST sizes the banks
        self.scamp, self.scamp_mode = SCAMP_BANKS in rom, 0
        # I/O bases taken from configuration registers, looked up on every port access: kept
        # until a configuration write or the next slice (code here may set registers too)
        self.io_bases: dict[str, Any] = {}
        self.smbus_block_read = b""  # the bytes of a block read still to come
        # the 32-byte block buffer (AUX_CTL, register 0Dh, bit 1: E32B) and the next byte's
        # place in it: read from the block data register, the pointer reset by reading control
        self.smbus_buffer, self.smbus_buffer_at = b"", 0
        self.firmware_hub: FirmwareHub | None = None
        self.tseg_guarded: range | None = None  # range(0): once the handler has moved there
        self.usb: ich_usb.UsbHosts | None = None
        self.ich_smi_status = False  # an ICH says in SMI_STS that software raised the SMI
        self.on_post_step: Callable[[], None] | None = None  # called at each new POST code
        self.kept_space = range(0)  # addresses above the RAM a driver has put something at
        self.delay_84 = False  # port 84h (a spare DMA page register) is a delay port too: Dell
        self.delay_loops: dict[bytes, bool] = {}  # delay port writes' code: in a bare loop?
        self.ich_gpio = bytearray(b"\xff" * 0x40)  # the ICH GPIO registers (_ich_gpio_byte)
        # the levels of its input pins, or None: the block not modelled (MSI's 815 boards tell
        # their variants by the pins they drive themselves; the Acer route sets it)
        self.ich_gpio_inputs: int | None = None
        self.sis_gpi_inputs = 0  # a SiS 5595's pins GPI12-GPI15 (bits 4-7 of ACPI register 1Dh)
        self.ich_gpe1_inputs = 0  # the inputs that hold their GPE1_STS bits set
        # VBE mode information for mode 101h (set by acer_setup): ed71d1 draws its logo through
        # the window segment it names without looking at the result, else over segment 0
        self.vbe_info = False
        self.svga: bytearray | None = None  # the memory of a card with VESA mode 103h
        self.svga_bank = 0
        # ICH power management I/O (PMBASE, LPC register 40h): registers read back, status
        # bits (e.g. TCO "intruder detected") are clear, the ACPI PM timer (+08h) runs
        self.pm_regs, self.pm_timer = bytearray(256), 0
        # VT82C686's SMBus host in its PM I/O space (+E0h-EFh, see _via_smbus): registers, the
        # state of a transfer (0 idle, 1 busy, 2 done) and the byte read
        self.via_smb, self.via_smb_state, self.via_smb_data = bytearray(16), 0, 0
        reliance = self.pci_devices.get((0, 0), b"")[0:2] == b"\x66\x11"
        self.champion = reliance and (17, 0) in self.pci_devices
        if self.champion:
            ram_mb = max(ram_mb, 32)  # (the smallest bank its POST tells from the others)
        host = self.pci_devices.get((0, 0))
        host_id = int.from_bytes(bytes(host[2:4]), "little") if host is not None else 0
        self.rdram = rdram.Rdram(host_id) if host_id in rdram.HOSTS else None
        self.spd = {
            0x50: self.rdram.spd() if self.rdram is not None else _dimm_spd(host_id, ram_mb)
        }
        self.spd_asked = False
        self.smbus_devices = {}  # other SMBus devices: address -> registers (_smbus_write)
        gl520 = self.smbus_devices[GL520_ADDRESS] = bytearray(256)
        for reg, value in GL520.items():
            gl520[reg] = value
        gl520[0x4E] = 0x80  # (a Winbond's bank select there, as after power-on)
        self.smbus_devices[0x2C] = bytearray(0x4E) + b"\x80" + bytearray(0xB1)  # (Winbond)
        self.smbus_result, self.smbus_idle = 0, 0  # (see _in: an end bit cleared too early)
        self.pam_base = 0x90 if host_id in PAM_AT_90 else 0x59
        self.vga_card_rom = None
        if host_id in VGA_CARD_HOSTS and not any(
            c[0x0B] == 0x03 for c in self.pci_devices.values()
        ):
            dev, fn, vendor, device = VGA_CARD
            cfg = bytearray(256)
            cfg[0:4] = struct.pack("<HH", vendor, device)
            cfg[8:12] = struct.pack("<I", 0x030000 << 8 | 0x01)
            self.pci_devices[(dev, fn)] = cfg
        if len(rom) > 0x20000:
            rom = rom[-0x20000:]  # the top 128 KB is what the CPU sees below 1 MB
        self.uc = Uc(UC_ARCH_X86, UC_MODE_16)
        # the interrupt table as after a reset (Unicorn starts with its limit at 0)
        self.uc.reg_write(UC_X86_REG_IDTR, (0, 0, 0x3FF, 0))
        # 16 MB of RAM (boot blocks and memory sizing use 32-bit addresses above 1 MB) and
        # the ROM mirrored at the top of the 4 GB address space, as on real hardware
        # The 64 KB above 1 MB are mapped onto low memory while the A20 gate is off (8042
        # output port bit 1 or port 92h bit 1), as POST's gate A20 test expects.
        self._low = ctypes.create_string_buffer(0x100000)
        self._hma = ctypes.create_string_buffer(0x10000)
        self.uc.mem_map_ptr(0, 0x100000, UC_PROT_ALL, ctypes.addressof(self._low))
        self.uc.mem_map_ptr(0x100000, 0x10000, UC_PROT_ALL, ctypes.addressof(self._hma))
        self.ram_top = ram_mb << 20  # ram_mb: the size of the DIMM in the SPD data too
        self.uc.mem_map(0x110000, self.ram_top - 0x110000)
        self.a20 = True
        # the gate is open when the 8042 output port (bit 1) or port 92h (bit 1) opens it
        self.a20_kbc, self.a20_fast = True, False
        self.kbc_command, self.kbc_queue, self.kbc_command_byte = 0, [], 0x41
        self.kbd_tested = False  # the keyboard's self-test result is still to come
        # the 8042's input port (command C0h): jumpers and switches; bit 2 is Acer's
        # password jumper (set: Ctrl-Alt-Esc asks for the password first)
        self.kbc_input_port = 0xBF
        # the self-test (AAh) takes a moment: its reply shows after this many status reads
        self.kbc_busy = 0
        # status reads that still show the output buffer empty after a byte of a reply was
        # read: the keyboard sends the next one a moment later (Dell's Phoenix waits for
        # the buffer to be empty after the acknowledgement)
        self.kbc_gap = 0
        # the input buffer is full for a moment after a command is written, until the 8042
        # has taken it: early Award 286 BIOSes (PETER286, BABY-286) wait for that bit after
        # the self-test command and treat a controller that never shows it as missing
        self.kbc_ibf = False
        # CF9h resets done in place (the CPU only, memory and chipset kept) before one ends
        # the run: Acer's boot block resets once after setting a CMOS flag
        self.cf9_resets_in_place = 0
        # the devices' configuration registers as after power-on, for a boot block that looks
        # whether a hard reset cleared them (Dell's of 2001-03: a mark in the ICH's E6h)
        self.power_on_pci: dict[tuple[int, int], bytes] | None = None
        self.event_wait_over = False  # (see _intr)
        self.kbc_mode = 0x01  # AMI keyboard controller mode (CAh/CBh): PS/2
        self.kbc_ram = bytearray(32)  # the 8042's internal RAM (byte 0: the command byte)
        # AMI keyboard controller version (A1h): "H" (with "F" WinBIOS 12/15/93, Jetway
        # J-403TG, tests A9h, rewrites the command byte and restarts POST, again and again)
        self.kbc_version = 0x48
        self.cpu_reset_pending = False
        # after an in-place reset with the F000 segment shadowed, CS still has the base
        # FFFF0000h of a reset (the ROM at 4 GB) until the first far jump (_cpu_reset)
        self.cs_alias, self.alias_hook = False, None
        self.cs_base = 0xFFFF0000  # where CS F000h starts then (or in SMM, see _smm_switch)
        self.eip_restored = True  # (see _go: a restart above 64 KB in protected mode)
        # the PIT's ticks per emulated cycle (a 33 MHz CPU; a driver may set another: NCR)
        self.pit_ticks_per_cycle = PIT_TICKS_PER_CYCLE
        # the least a channel-0 latch advances the count (see _out; NCR sets 0Ch)
        self.pit0_latch_floor = 0x25
        # system management mode, for a BIOS that needs it (ACER_SMI_WAIT): where its memory
        # starts, an SMI or RSM to carry out between two runs, the instruction that raised the
        # last SMI, and the CPU's state outside SMM (None: not in SMM)
        self.smm, self.smbase, self.smi_pending, self.rsm_pending = False, 0x30000, False, False
        self.smi_from, self.smi_io = -1, 0  # (smi_io: see SMM_IO_STATE)
        self.smm_outside: tuple[Any, dict[int, int], bool] | None = None
        self.smi_ack_pending = False  # Dell's SMI waits to skip (DELL_SMI_WAIT)
        # AST's Bravo MS (1998): its PIIX4 is device 1, and POST calls the SMM handler with the
        # global release bit of PM1 control
        self.release_smi = False
        # Dell's NVRAM through its SMM handler (set by dell_setup): B2h = 67h asks for the
        # next byte, which the handler puts in B3h; it reads 00h, an empty NVRAM (the
        # service tag, asset tag and their checksums)
        self.dell_nvram = False
        self.ran_in_ram, self.flush_pending = False, False  # (see _out, port 80h)
        # SMRAM (see SMRAM_REGS): open, a change still to apply, and what the side not in
        # view holds (the video memory while SMRAM is open, else the SMRAM)
        self.smram_open, self.smram_pending, self.smram_hidden = False, False, bytes(0x20000)
        self.smram_size = 0x20000  # from A0000 on
        # registers of bus 0 written, by device and function, also where no device answers:
        # which chipset a BIOS without IDs is for (acer_setup)
        self.pci_written: dict[tuple[int, int], set[int]] = {}
        # the same for D0000-DFFFF, where ALi's M1521/M1531 can show the half at B0000
        self.smram_at_d000, self.smram_d000_pending = False, False
        # (address, bytes before, bytes written) before the change is applied: see _k7_video
        self.smram_early: list[tuple[int, bytes, bytes]] = []
        # a "jmp $" with interrupts off where the hardware resets the PC (ASRock boot blocks
        # program the clock generator over the SMBus and wait for the reset that follows)
        self.spin_resets, self.spin_cmos = 0, b""  # (see _waits_for_reset)
        # floppy disk controller (765/82077) without disks: commands and results, the drives'
        # cylinders, IRQ 6 after reset, recalibrate and seek (POST tests the controller)
        self.fdc_cmd, self.fdc_results, self.fdc_pcn = [], [], [0, 0, 0, 0]
        self.fdc_pending, self.fdc_dor, self.fdc_reset_sense, self.fdc_st0 = False, 0, 0, None
        # no drive on the cable: recalibrate and seek end "not ready", the drive status shows
        # neither ready nor track 0 (Novell's ATterminal offers its setup only at an error:
        # "601-Diskette error")
        self.fdc_no_drive = False
        # the drives on the cable otherwise: recalibrating another one never finds track 0
        # (abnormal end, seek end, equipment check), as IBM's POST looks for drive B
        self.fdc_drives = 4
        self.fdc_waking = 0  # status reads after the reset that still find it not ready
        # a restart through the keyboard controller resets only the CPU (MR BIOS restarts POST
        # that way); otherwise it stops the run as "reset", for a new POST
        self.kbc_reset_in_place = False
        # port 92h: bit 0 as written; bit 7 is a slow clock on a chipset whose POST counts reads
        # during one phase of it (NEC PowerMate 486)
        self.port92_bit0 = 0
        self.icl = full_rom.startswith(ICL_MARK)
        self.port92_clocked, self.port92_reads = PORT92_WAIT in full_rom, 0
        self.kbc_last = 0xFF
        # rtc_frozen: the clock (RTC seconds, timer ticks) stops, for a setup redrawing its
        # clock lines on every page
        self.rtc_frozen = False  # power-on: system flag 0
        # register 0Dh, read-only: bit 7 says that the battery kept the CMOS. After a power loss
        # it is clear and set by the first read (None: a byte of the CMOS like the others)
        self.rtc_valid: int | None = None
        self.uc.mem_write(0x100000 - len(rom), rom)
        if len(rom) == 0x10000:  # many boards mirror a 64 KB BIOS at E0000 too
            self.uc.mem_write(0xE0000, rom)
        self.uc.mem_map(0xFFF00000, 0x100000)
        self.uc.mem_write(0x100000000 - len(full_rom), full_rom)
        # Above the RAM there is no memory: writes are lost and reads return FFh, which is how
        # memory sizing finds the end of RAM. Pages are mapped on first access.
        self.uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._open_bus_map)
        self.uc.hook_add(UC_HOOK_MEM_READ, self._open_bus_read, None, self.ram_top, 0xFFEFFFFF)
        self.smi_flag_wait = SMI_FLAG_WAIT in hints + rom
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self._apic_smi, None, 0xFEE00300, 0xFEE00303)
        self.dell_server = DELL_SERVER in full_rom
        self.csb5 = self.dell_server  # (its SMBus host's base in 0:0Fh.0 90h; or acer_server)
        # Time passes while a program polls the BIOS tick counter (0040:006C), as if the
        # timer interrupt were running, so "wait N ticks" delay loops come to an end
        self.tick_reads = 0
        self.uc.hook_add(UC_HOOK_MEM_READ, self._tick_read, None, 0x46C, 0x46F)
        # programs that look at the BIOS key buffer themselves instead of asking INT 16h
        # (PhoenixBIOS 4.0 Release 6.0.6 setup, ASUS SP-AX): waiting is seen there too
        self.uc.hook_add(UC_HOOK_MEM_READ, self._buffer_look, None, 0x41A, 0x41B)
        # INT 09h set up: a keyboard interrupt that had no handler yet can come now
        self.uc.hook_add(UC_HOOK_MEM_WRITE, lambda *a: self._irq1_again(), None, 0x24, 0x27)
        self.keys = list(keys or [])
        self.cmos = bytearray(cmos or bytes(128))
        self.cmos_index = 0
        # what was last written to port 70h (NMI bit included), read back there: Gigabyte's
        # 6VTX/6VX7 AMI walks the CMOS down by "in al,70h / dec ax" and looped for ever
        self.cmos_index_written = 0
        self.cmos_hi, self.cmos_hi_index = bytearray(128), 0  # upper 128 bytes (ports 72-75h)
        # VGA planar graphics (16-color modes): four 64 KB planes behind A0000-AFFFF, written
        # through the sequencer map mask and the graphics controller (write modes 0-3, latches)
        self.video_mode = 3
        self.graphics_font = None  # (font, height) a program draws its text with, if not VGA's
        self.graphics_grid = None  # the grid that recognised a screen well (kept on restore)
        self.graphics_pitch = (
            0  # the lines from one row of that font to the next, if not its height
        )
        # a program that saves what it draws over (Compaq's Computer Setup: its pull-down
        # lists): the CPU reads the plane selected in the graphics controller
        self.planes_read_back = False
        self.vga_planes = [bytearray(0x10000) for _ in range(4)]
        self.vga_latch, self.vga_seq, self.vga_gc = [0] * 4, bytearray(8), bytearray(16)
        self.vga_seq[2], self.vga_gc[8] = 0x0F, 0xFF  # as the VGA BIOS leaves them
        self.vga_seq[2], self.vga_gc[8], self.vga_index = 0x0F, 0xFF, [0, 0]
        # characters written over the ROM's fonts since the mode set (their place in plane 2 / 32)
        self.font_loaded: set[int] = set()
        self.uc.hook_add(UC_HOOK_MEM_WRITE, self._vga_write, None, 0xA0000, 0xAFFFF)
        self.vga_read_hook: int | None = None
        self._hook_planes()
        self.port61 = 0
        self.port63 = 0x10  # bit 4: a keyboard clock line some 386 boards read at 63h
        self.xt_ppi = False  # an XT's 8255 programmed through 63h: port 62h reads its port C
        self.vga_status = 0
        self.palette_regs, self.dac = list(DEFAULT_PALETTE), list(DEFAULT_DAC)
        self.blink, self.dac_index = True, [0, 0]
        self.dac_pages, self.dac_page = False, 0  # (INT 10h AX=1013h: 16 pages of 16 colors)
        self.char_height, self.scan_lines = 16, 400  # set by INT 10h AH=12h BL=30h + mode set
        self.pit_reload = self.pit_cycles = 0
        # channel 2 in mode 0: its output low until the count is over, as in the chip (set by a
        # driver; else it changes with every read, which ends the other boards' waits sooner)
        self.pit2_one_shot = False
        self.pit_read_high = self.pit_write_high = False
        self.pit2_latch = None  # channel 2's count as latched (43h <- 80h), until read
        self.pit0_access = self.pit2_access = 3  # bytes read and written: 1 low, 2 high, 3 both
        self.pit2_gate_reads = 0  # port 61h reads when channel 2's gate was opened
        self.pit2_mode = None  # channel 2's mode once set (2 and 3 reload: periodic)
        self.pit_hook, self.pit_active, self.pit_used_in_slice = None, False, False
        # a gate left open with nobody reading the counter: the hook is parked (it costs a call
        # for every block) and comes back when the program uses channel 2 again
        self.pit_idle, self.pit_parked, self.no_hook = 0, False, None
        self.key_idle, self.key_gap = 0, 0
        self.reply_grace = 0  # blocks a command reply waits for its poll before IRQ 1
        self.keyboard_grace = 0  # the same for the keyboard's own replies (a driver sets it)
        self.irq1_in_service = False
        # IRQ 0 delivered and not yet ended (nested: inside IRQ 1's handler); the register
        # OCW3 chose for reads of 20h (True: in service, False: requested, None: none yet)
        self.irq0_in_service, self.irq0_nested = False, False
        self.pic_ocw3: bool | None = None
        self.idle_looks = 0  # INT 16h looks at an empty buffer since the last key
        self.disasm, self.block_cycles = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_16), {}
        # DIVs that faulted once get a hook that keeps them from faulting again: Unicorn never
        # ends an exception that a hook took over, so a second fault would be a double fault
        # and a third shuts the CPU down (Fujitsu-Siemens D1185's Phoenix)
        self.div_sites, self.div_new, self.div_guard = set(), [], None
        self.disasm_detail = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_16)
        self.disasm_detail.detail = True
        self.in_emulation, self.wanted_hooks = False, set()
        # Hooks are never removed inside a callback (Unicorn may still be using them): they are
        # retired here and removed between two runs; a retired hook does nothing meanwhile.
        self.stale_irq0 = 0  # calls of a retired irq0_hook since the last restart
        self.buffer_looks = 0  # looks at an empty key buffer in a row
        self.irq1_blocked = 0  # calls of the keyboard hook while IRQ 1 is held back
        self.irq1_parked = False  # the keyboard hook removed for that, to come back
        self.retired_hooks, self.hook_generation = [], {
            "pit_hook": 0,
            "irq_hook": 0,
            "irq0_hook": 0,
            "dram_hook": 0,
            "row_hook": 0,
            "aux_hook": 0,
            "alias_hook": 0,
            "attribute_hook": 0,
        }
        # IRQ 12 for a mouse reply in the 8042 (see _aux_irq); aux_mark: kbc_reads when the
        # last one was raised (once per byte)
        self.aux_hook, self.aux_mark = None, -1
        # ALi M1489/M6117 memory sizing (register 10h = F8h): the first 16 KB seen again
        # every 4 KB (_ali_low_alias, installed only once a ROM sets that up)
        self.ali_alias_hook = None
        # DRAM row 0 set to size 0 (ROW_SIZED_HOSTS): the memory reads as nothing meanwhile,
        # what it held is put back when the row returns
        self.dram_hook, self.dram_saved, self.dram_hidden = None, None, 0
        self.row_aliased = 0  # end of DRAM row 0 while the RAM is seen again in it (0: off)
        # bytes written to it there, by RAM address, until the RAM itself is written; only for
        # ALi hosts, whose sizing writes the same cell through several of its addresses
        self.row_hook, self.alias_writes = None, {}
        host = self.pci_devices.get((0, 0))
        self.row_shift = (
            ROW_SIZED_HOSTS.get(int.from_bytes(bytes(host[2:4]), "little")) if host else None
        )
        # PIT channel 0 (system timer, IRQ 0; only with timer_irq): mode, whether it counts,
        # and a raised IRQ 0 waiting until the PIC and the CPU accept it
        self.pit0_mode, self.pit0_running, self.pit0_write_high = None, False, False
        self.irq0_pending, self.irq0_hook = False, None
        self.pit0_short = 0  # instructions until a count of mode 0 below 100h is over
        self.pit0_low = 0  # low byte of a two-byte count
        self.rtc_pending, self.rtc_flags = False, 0  # RTC periodic interrupt (IRQ 8), register C
        self.rtc_flag_reads = 0  # reads of register C since its flags were last set by time
        # port 61h reads at the last look at register C, and at its last periodic flag
        self.rtc_flag_refresh, self.rtc_period_from = 0, 0
        self.rtc_a_reads = 0  # reads of register A (its update-in-progress bit comes and goes)
        self.pit0_count, self.pit0_latch, self.pit0_read_high = 0xFFFF, None, False
        # channel 1 (DRAM refresh): count, reload, access mode (1 low, 2 high, 3 both), latch
        self.pit1_count, self.pit1_reload, self.pit1_access, self.pit1_mode = 0x12, 0x12, 1, 2
        self.pit1_latch, self.pit1_read_high, self.pit1_write_high = None, False, False
        self.pit1_ticks = 3  # (a driver may set it: _pit1_step)
        # start in the ROM at 4 GB as a 386 does (_reset_alias), for a POST that stays there and
        # tests the RAM at F0000h (a driver sets it)
        self.alias_start = False
        # channel 0 timed while a program latches it: cycles counted by the PIT block hook
        self.pit0_timing, self.pit0_cycles, self.pit0_mark = False, 0, 0
        self.pit0_refresh_mark = 0  # (refresh_reads at the last latch of channel 0)
        # its output, and its status byte latched by the 8254's read-back command
        self.pit0_output, self.pit0_status = 1, None
        self.pit0_square = False  # channel 0 in mode 3 (written through 43h)
        self.max_instructions = max_instructions
        self.max_seconds = MAX_SECONDS
        self.key_polls = 0
        self.ticks = 0
        # refresh toggles read since the last timer tick; a slice ends at a tick's worth while
        # IRQ 0 can come (refresh_cut)
        self.refresh_toggles, self.refresh_cut = 0, False
        self.port61_pairs = PORT61_PAIR in full_rom
        self.irq0_rests, self.irq0_waits = self.icl, 0  # (see _irq0)
        self.rtc_reads = 0
        # reads of one CMOS register above the clock's with no CMOS write between: a POST
        # waiting there for what code left out sets (an SMI handler: Gigabyte 6VTX polls 7Eh)
        self.cmos_polled, self.cmos_polls = -1, 0
        # beeps: the speaker on (port 61h bits 0-1) for BEEP_READS reads of port 61h at least
        # (key clicks and timer 2 uses are shorter); refresh_reads counts all of them
        self.beeps, self.beep_from, self.refresh_reads = 0, 0, 0
        self.stopped_reason = ""
        self._init_bda()
        # INT 10h's text pages, for a program that keeps its windows in them (IBM's SurePath
        # Setup of 1993-94: a page for each open window); else all calls draw on page 0
        self.text_pages, self.page = False, 0
        self._clear_screen(0x07)
        for height, addr in FONT_ADDRS.items():
            self.uc.mem_write(addr, FONTS[height])
        # (a SiS 6205 on the board: POST unpacks its video BIOS and gives it a part of the RAM, the
        # host's 87h-8Fh, but not while there is a ROM at C0000, which is another card's)
        if self.pci_devices.get((0x13, 0), b"")[0:4] != SIS_6205_AT_13[:4]:
            self._video_rom()
        if (2, 0) in self.pci_devices and self.pci_devices[(2, 0)][0:4] == struct.pack(
            "<HH", 0x1234, 0x1111
        ):
            self.vga_card_rom = self._pci_option_rom(0x1234, 0x1111)
        self.crtc = {0x3B4: [0, bytearray(32)], 0x3D4: [0, bytearray(32)]}  # index, registers
        self.dma_pages = bytearray(16)
        # the page registers also at 481h-48Fh (always: Intel's 1993 Phoenix BIOS Plus tests
        # them) and, for a driver that asks, at 401h-40Fh and 4C1h-4CFh (Phoenix 4.03 M1:
        # a table of 21 page ports)
        self.dma_pages_ext = False
        # 8237 DMA controllers: 8 address/count registers each (16 bit, written and read low
        # byte then high byte through a flip-flop)
        self.dma_regs = [[0] * 8, [0] * 8]
        self.dma_flipflop = [False, False]
        # with Intel's EISA bridges (ESC_DMA_COUNTS): cleared by a write to the channel's count
        self.dma_high: dict[tuple[int, int], int] | None = None
        if any(c[0:4] == b"\x86\x80\x82\x04" for c in self.pci_devices.values()):
            self.dma_high = {}
        self.dma_modes = [0] * 4  # the first controller's mode registers (port 0Bh)
        # memory writes from I/O hooks, made between two runs (_dma_request, _eisa_shadow)
        self.mem_writes: list[tuple[int, bytes]] = []
        # Shadow RAM for C0000-FFFFF as Intel 430/440 chipsets have it (PAM registers 59h-5Fh of
        # PCI 0:0): read from the ROM or RAM, writes dropped or kept, in 16 KB blocks. Only used
        # once the code accesses PCI configuration space; older BIOSes see plain RAM there.
        self.pci_addr, self.pci_used, self.pam = 0, False, [0] * 7
        self.pci_cse, self.pci_forward = 0, 0  # configuration mechanism #2 registers
        self.hwmon_index, self.apm_status, self.apm_command = 0xFF, 0, 0
        # Headland HT101/102 (286 boards, about 1988): index at 1EDh, data at 1EFh, read back
        self.acc_regs = bytearray(256) if any(s in rom + hints for s in ACC_PORTS) else None
        self.acc_index, self.acc_hidden, self.acc_rom = 0, b"", full_rom
        self.headland_index, self.headland = 0, bytearray(256)
        self.hwmon_divisors = dict(HWMON_DIVISORS)
        self.hwmon_winbond: bool | None = None  # (not chosen yet: ITE's layout)
        self.hwmon_started = False  # 40h = 01h written (Winbond's start bit or an ITE limit)
        self.hwmon_bank = 0  # Winbond's bank (4Eh bits 0-2): temperatures 2 and 3 at 50h/51h
        self.via_hwmon = bytearray(0x80)  # VT82C686A's monitor registers (see VIA_HWMON)
        for index, value in VIA_HWMON.items():
            self.via_hwmon[index] = value
        self.reset_control = 0  # port CF9h
        self.umc = self.pci_devices.get((16, 0), b"")[0:2] == bytes.fromhex("6010")
        if self.umc:  # after reset: reads from the ROM, writes to the RAM behind it
            self.pam = [0x20] + [0x22] * 6
        self.sis496 = self.pci_devices.get((5, 0), b"")[0:4] == bytes.fromhex("39109604")
        # ALi M1489 (486, configured through ports 22h/23h, unlocked with C5h in register
        # 03h before each access): found by that unlock, not in the ROM
        self.ali, self.ali_unlocked, self.ali_index = False, False, 0
        # an ALi M1429, whose shadow registers mean something else (_ali_shadow): known by
        # the entry for C0000 in PhoenixBIOS 4.0's table of shadow registers
        self.ali_m1429 = M1429_SHADOW in rom
        # its IDE part: ID port F4h (30h opens it), index F8h, data FCh; 00h its revision
        self.ali_ide = {0xF4: 0xFF, 0xF8: 0}
        self.ali_ide_regs = bytearray([0x57, 0x02]) + bytearray(254)
        self.ali_under_cache = b""  # RAM while the L2 cache takes all cycles (M1489)
        # 13h <- C5h (ALi M6117's unlock): its registers read back as written, nothing else
        # of the ALi model (a1320v15, w1380 and other M6117 boards: 15h written and read
        # until its low bits are clear, for ever while locked)
        self.m6117_unlocked = False
        # registers of the chipset with KEY_1409. 0Ch: Acer's POST uses no shadow RAM when bits
        # 7-5 (the revision, it seems) are 0
        self.key_regs: bytearray | None = None
        if KEY_1409.search(rom):
            self.key_regs = bytearray(256)
            self.key_regs[0x0C] = 0x20
        self.neat = self.not_neat = False  # C&T NEAT shadow RAM on (see _ali_write)
        # UMC UM8498F behind 28h/2Ah, found by its unlock (see _um8498_out): 0 locked, 2 open
        self.um8498_phase, self.um8498_index, self.um8498_regs = 0, 0, bytearray(256)
        self.scat = False  # C&T F82C235 registers behind 22h/23h (set by chips_setup)
        self.serverworks = False  # host register 73h as shadow control (set by ami7_setup)
        # 256 KB flash chips with A17 on a general purpose output (set by acer_setup), and the
        # Super I/O's index and data register for that: see _flash_bank
        self.acer_flash, self.sio_gp_index, self.sio_gp1 = False, 0, 0
        self.piix4_gpo0_low = False
        self.piix4_gpi = PIIX4_GPI
        self.acer_flash_512 = False  # 512 KB of flash (set by acer_setup), see _flash_pins
        # port 94h bit 3 as address line 16 of a 128 KB flash chip (NEC PowerMate 486: its
        # setup is in the lower half): the half that is not shown (see _flash_half)
        self.port94, self.flash_half = 0xFF, b""
        # a 128 KB flash whose half at F0000 the keyboard controller selects (see _kbc_half)
        self.kbc_halves = rom if KBC_HALF in rom and len(rom) == 0x20000 else b""
        if len(rom) == 0x20000 and FLASH_HALF in rom:
            self.flash_half = rom[:0x10000]
        # Hippo DCA2's latch at port E0h (E0_SHADOW), 0 after a reset; None: not there
        self.e0_latch: int | None = 0 if E0_SHADOW in rom else None
        self.esc_flash = ESC_FLASH in full_rom and len(full_rom) == 0x40000
        self.logic_chip = LOGIC_CHIP_F0 in full_rom and len(full_rom) == 0x40000
        self.multiplier_set = 0  # (1: written, the CPU has still to halt; 2: set)
        # HP's chip (HP_CHIP): its index port, the index and its registers (see _hp_write)
        chip = HP_CHIP.search(rom)
        self.hp_port = int.from_bytes(chip[1], "little") if chip else 0
        self.hp_index, self.hp_regs, self.hp_lower = 0, bytearray(b"\xff" * 256), False
        self.hp_flash = full_rom if self.hp_port and len(full_rom) == 0x40000 else b""
        # Siemens Nixdorf's flash banks (FLASH_BANK_PORT, FLASH_BANK_PCI): the whole flash, the
        # bank seen, the registers of the chip at 26h/27h (its pins read high at first)
        self.bank_chip = FLASH_BANK_PORT in full_rom
        self.bank_flash = full_rom
        self.bank_shown = len(full_rom) // 0x20000 - 1
        self.bank_index, self.bank_regs = 0, bytearray(b"\xff" * 256)
        self.a16_switch = len(rom) == 0x20000 and A16_SWITCH in rom  # (see A16_SWITCH)
        self.intel_flash = len(rom) == 0x20000 == len(full_rom) and (b"AMIBIOSC" in rom or self.icl)
        # (256 KB on ICL's x453: a 28F002BX-T, its parameter blocks 8 KB each)
        self.intel_flash_2m = self.icl and len(full_rom) == 0x40000
        self.intel_flash |= self.intel_flash_2m
        self.intel_flash_command, self.intel_flash_shown = 0, None
        self.scat_regs = bytearray(b"\xff" * 256)
        self.scat_regs[0x40], self.scat_regs[0x45], self.scat_regs[0x48] = 1, 0x37, 0xC0
        self.cr0_at_reset = 0  # (set by a driver whose POST checks it: chips_setup)
        # the POST screen: the screen as it was when the program, started at the reset
        # vector, took its first key (DEL, F1 at the error pause), as a person sees it
        self.from_reset = False
        self.post_screen: Screen | None = None
        # the last screen with text before the first key, at a new POST code or before a clear
        # (mode set, a full-screen scroll): what POST showed when it goes into setup by itself
        # (AMI Hi-Flex boards that set up a new processor: no error pause, no key)
        self.cleared_screen: Screen | None = None
        self.fill_solid_font = False  # see screen() (set by winbios_setup)
        self.mylex_counter = False  # port 800h counts bytes (set by mylex_setup)
        self.protect_socket = False  # see _protect (set by mr_setup)
        self.protect_e000 = False  # see _protect (set by phoenix_setup)
        self.sis471 = False  # SiS 85C471 shadow RAM in register 52h (see _ali_write)
        self.below50 = False  # a register under 50h written behind 22h/23h (not a SiS 85C471)
        self.msr_patch_end = 0xFE000  # where _patch_msr_reads stops patching
        # every 8042 reply comes a moment after its command (see _kbc_command; Mylex MVI486)
        self.kbc_reply_later = False
        self.invalid6 = 0  # invalid instructions handed to the ROM's INT 06h handler
        # a write through CS in protected mode (into the ROM): the CPU raises #GP there,
        # Unicorn checks no segment types; the address of the instruction, for the run loop
        self.gp_at: int | None = None
        self.io_reads: dict[int, int] = {}  # ports a board's set-up answers with fixed values
        self.ali_regs = bytearray(256)
        if self.stpc:
            # the core's identification register, it seems (as on Cyrix's 486s): POST names 1Ah
            # "STPC Client" and 1Bh "STPC Client-DX2" (which of them a board has is a choice here)
            self.ali_regs[0xFE] = 0x1A
        self.opti_regs = bytearray(256)  # OPTi: data port 24h behind index 22h
        self.opti_wrote = False  # (reads of 24h answer only once POST has used it)
        self.opti_alias = OPTI_ALIAS in full_rom
        # PicoPower Vesuvius-LS: index -> value, None on other boards (see VESUVIUS_CODE)
        self.vesuvius_index = 0
        self.vesuvius: dict[int, int] | None = {} if VESUVIUS_CODE in rom else None
        self.amd_flash = len(full_rom) == 0x40000 and self.vesuvius is not None
        self.amd_flash_cycle = 0  # how many of the two unlock cycles have come
        self.via_index, self.via_regs = 0, bytearray(256)  # VIA: ports A8h/A9h
        self.via_wrote = False  # (the same for reads of A9h)
        if self.sis496:  # AMI sizes each DRAM bank at address 0 with the others' ends at 0
            self.uc.hook_add(UC_HOOK_MEM_READ, self._sis496_bank_read, None, 0, 0xF)
        if bytes(self.pci_devices.get((0, 0), b"")[0:4]) == SIS_5600:
            # (A12, and A14 on a 16 MB DIMM of 11 rows and 2 internal banks)
            for at in (0, 0x1000, 0x4000) if ram_mb == 16 else (0, 0x1000):
                self.uc.hook_add(UC_HOOK_MEM_READ, self._sis5600_bank_read, None, at, at + 0xF)
        self.rom_view = bytes(self.uc.mem_read(SHADOW_BASE, 0x40000))
        self.shadow = bytearray(0x40000)
        self.shadow_used = [False] * 16  # anything written to a block's shadow RAM yet
        self.shadow_newer = [False] * 16  # shadow RAM written while a stale view is shown
        self.shadow_before = None  # what was readable before a pending register change
        self.rom_dirty: set[int] = set()  # blocks whose ROM view changed (_eisa_shadow)
        # the ROM under cache lines used as RAM, by 4 KB page (cache_as_ram; None: not done)
        self.under_cache: dict[int, bytes] | None = None
        self.pam_valid = True  # False once the chipset turns out not to have Intel PAM
        self.pam_at_59 = False  # (an i810 host whose BIOS uses 59h-5Fh: see _pci_write)
        # VIA: a host bridge the ROM names has shadow RAM through 61h-63h (Intel's PAM
        # registers 59h-5Fh are DRAM settings there); beside an AMD host, and for AMI BIOSes
        # that name no chipset (which may be SiS boards, whose 61h-63h are DRAM settings),
        # plain RAM. A VIA host inferred beside a VIA south bridge the ROM names has them too
        # (626cc15, VT82C691 + 686: its DRAM sizing writes at F0000 went into the plain RAM,
        # the boot block's ROM checksum failed and it beeped in its recovery). The SMBus
        # where boot blocks expect it before they set it
        via_host = self.pci_devices.get((0, 0), b"")
        host_named = _named(rom + hints, 0x1106, int.from_bytes(bytes(via_host[2:4]), "little"))
        self.via_shadow_reset = (
            via_host[0:2] == b"\x06\x11"
            and not host_named
            and any(_named(rom + hints, 0x1106, i) for i in VIA_SOUTH)
        )
        # (a host the driver gives is one, too)
        self.via_shadow = via_host[0:2] == b"\x06\x11" and (host_named or devices is not None)
        self.via_shadow = self.via_shadow or self.via_shadow_reset
        # VT82C686: its PM I/O where the chip leaves it (5000h) for BIOSes that never set it
        # (MSI MS-6316 reads 50CAh, wants 2020h clear, and its SMBus at +E0h)
        south = self.pci_devices.get((7, 0), b"")
        self.via_pm_base = 0x5000 if bytes(south[0:4]) == b"\x06\x11\x86\x06" else 0
        # SiS 96x / ALi M1563 (ami7chip): their SMBus registers, end flag owed to a poll;
        # only the sets _sis_mutiol_devices and _ali_m1563_devices build (SiS 5597 boards
        # are SiS too, with PAM and without this SMBus)
        chip_host = bytes(self.pci_devices.get((0, 0), bytearray(4)))
        chip_south = bytes(self.pci_devices.get((3, 0), bytearray(4)))
        sis = chip_host[0:2] == b"\x39\x10" and (
            int.from_bytes(chip_host[2:4], "little") in SIS_MUTIOL_HOSTS
        )
        ali = (
            int.from_bytes(chip_south[0:2], "little") in ALI_VENDORS
            and int.from_bytes(chip_south[2:4], "little") in ALI_SOUTH
        )
        self.sis630 = chip_host[0:4] == SIS_630
        if self.sis630:
            self.smram_size = 0x10000
        self.sis_phoenix = sis and SIS_PHOENIX in full_rom  # (the 96x's reset, ACPI base, GPIO)
        self.sis_pm = self.sis630 or self.sis_phoenix  # (the ACPI registers of the 630 datasheet)
        self.sis_apc = bytearray(128)  # (see _sis_rtc_bank)
        self.chip_smbus = "sis" if sis or self.sis630 else "ali" if ali else ""
        self.chip_smbus_end, self.chip_smbus_bar = False, bytearray(2)
        # an ALi M7101 power management unit the ROM names (in a table of its devices) on a
        # board modelled with another chipset (PCChips' ALi boards get the 440BX: M816LMR,
        # M817LMR): at device 11h, its SMBus host in its own layout (_m7101_write)
        self.m7101 = bytearray(8)
        self.m7101[0] = M7101_IDLE
        self.m7101_key = (17, 0)
        if ali and int.from_bytes(chip_south[2:4], "little") in (0x1533, 0x1543):
            # (an M1533/M1543 board modelled with the M1563's set: what its POST writes to
            # device 3 is the M7101's, SMBus base at 14h - PCChips M751: 440h)
            self.chip_smbus, self.m7101_key = "m7101", (3, 0)
        named = rom + hints
        if (
            not self.chip_smbus
            and not any(c[0:2] == b"\xb9\x10" for c in self.pci_devices.values())
            and (17, 0) not in self.pci_devices
            and _named(named, 0x10B9, 0x7101)
            and _named(named, 0x10B9, 0x1533)
        ):
            self.pci_devices[(17, 0)] = pci_config(0x10B9, 0x7101, 0x068000)
            self.chip_smbus = "m7101"
        self.sis_cleared_reads = -1  # reads since the SiS status was cleared (-1: not cleared)
        if self.chip_smbus and not self.sis630:
            self.pam_valid = False  # (no Intel PAM: C0000-FFFFF plain RAM)
        if sis:
            # SiS 645-era hosts: the top of memory in 8Eh-8Fh (MB x 16), which AMIBIOS 7 reads
            # back after its sizing (ASUS P4S55FX: 0 made its log2 loop at F000:1AD7 endless)
            self.pci_devices[(0, 0)][0x8E:0x90] = (ram_mb << 4).to_bytes(2, "little")
        # ALi M1541 (Aladdin V), M1531 (Aladdin IV, M1531B datasheet 1531DSB1) and M1521
        # (Aladdin III, datasheet of 11/96): shadow RAM per 16 KB in 56h-59h (M1531, M1521:
        # 4Ch-4Fh), DRAM rows in 60h-6Fh
        aladdin_host = bytes(self.pci_devices.get((0, 0), b"")[0:4])
        self.aladdin = aladdin_host in (
            b"\xb9\x10\x41\x15",
            b"\xb9\x10\x31\x15",
            b"\xb9\x10\x21\x15",
            b"\xb9\x10\x21\x16",
            b"\xb9\x10\x61\x15",
        )
        self.aladdin_pro = aladdin_host == b"\xb9\x10\x21\x16"  # (M1621: shadow in 84h-87h)
        self.aladdin_shadow = 0x4C if aladdin_host[2:] in (b"\x31\x15", b"\x21\x15") else 0x56
        self.aladdin_v = aladdin_host == b"\xb9\x10\x41\x15"
        # the SMRAM control register (0: not one of this kind)
        self.aladdin_smram = 0x48 if self.aladdin_shadow == 0x4C else 0x55 if self.aladdin_v else 0
        self.m7101_acpi = bytearray(64)  # (the M7101's ACPI ports: _m7101_acpi_offset)
        # the M1561's graphics at bus 1, 0.0: POST writes to its registers through the base in
        # 14h without looking whether it is there (its IDs are not documented: left 0)
        self.artx_vga: bytearray | None = None
        if aladdin_host == b"\xb9\x10\x61\x15":
            self.artx_vga = pci_config(0, 0, 0x030000)
            self.artx_vga[0x14:0x18] = (0xF9000000).to_bytes(4, "little")
        if self.aladdin:
            self.chip_smbus, self.m7101_key = "m7101", (3, 0)
            self.pam_valid, self.pam_base = True, 0x100
            if self.artx_vga is None:
                self.uc.hook_add(
                    UC_HOOK_MEM_WRITE, self._alias_write, None, self.ram_top, 0xFFEFFFFF
                )
            # the VGA ROM points INT 10h into itself (Gateway's AMIBIOS 6 takes an INT 10h
            # still in F000 for no VGA BIOS, finds a monochrome card in the RAM at B0000 and
            # draws its setup there in mode 7)
            self._video_rom(hook_int10=True)
            self.rom_view = bytes(self.uc.mem_read(SHADOW_BASE, 0x40000))
        if any(c[0:2] == b"\x06\x11" for c in self.pci_devices.values()):
            self.smbus_base = 0x400
            # plain RAM; with a VIA host until the BIOS sets 61h-63h, but for the one inferred
            # beside a VIA south bridge (via_shadow_reset) the ROM from the reset on: writes
            # before then go nowhere (626cc15's DRAM sizing writes at F0000)
            self.pam_valid = self.via_shadow_reset
            # (AMD Athlon boards shadow through the CPU's fixed-range MTRRs instead, GA-7ZXE)
        if self.via_shadow:
            self.pam_base = 0x100
        # (not beside AMD's own north bridges, whose boards ran as plain RAM before: k71001)
        self.k7_mtrr = (
            K7_SYSCFG in rom + hints
            and self.pam_base != 0x90
            and self.pci_devices.get((0, 0), b"\0\0")[0:2] != b"\x22\x10"
        )
        if self.k7_mtrr:  # reads from the ROM until the MTRRs send them to DRAM
            self.via_shadow, self.pam_valid, self.pam_base = False, True, 0x100
            self.pci_used = True
        if self.pci_devices.get((0, 0), b"")[0:4] == SIS_501:  # (53h-56h: see _sis501_pam)
            self.pam_base, self.pci_used = 0x100, True
        if self.pci_devices.get((0, 0), b"")[0:4] in (SIS_5511, SIS_5597, SIS_630):
            # SiS 5597: its shadow registers are 70h-76h (see _pci_write), 59h-5Fh are others
            # (a 530's POST writes 40h to 5Ch, which looked like no Intel PAM: all plain RAM);
            # the 630's are 70h-73h
            self.pam_base, self.pci_used = 0x100, True
            # its south bridge (40h bit 0) selects the flash from FFF80000h on: a 256 KB chip is
            # seen twice below 4 GB (ea72c0r0 copies its packed modules from FFF90000h)
            if len(full_rom) == 0x40000:
                self.uc.mem_write(0xFFF80000, full_rom)
        self.board_chips: dict[int, BoardChip] = {}  # by their ports
        if self.sis_phoenix:  # the audio function's I/O at A000h: POST waits while its codec is
            self.board_chips.update(dict.fromkeys(range(0xA000, 0xA100), IdleChip()))  # busy
        self.alr = ALR_A20 in full_rom
        self.e000_copy = E000_COPY in full_rom
        self.recovery_jumper = any(code in full_rom for code in RECOVERY_JUMPER)
        if self.alr:
            self.board_chips.update(dict.fromkeys(range(0xC00, 0xC50), Latches()))
        # (see ATTRIBUTE_RAM; the RAM itself does not take such a write: what it held is kept in
        # attribute_saved until they end)
        self.attribute_chip = Latches() if ATTRIBUTE_RAM in full_rom else None
        self.attributes, self.attribute_saved = bytearray(0x2000), dict[int, bytes]()
        self.attribute_hook = None
        if self.attribute_chip:
            self.board_chips.update(dict.fromkeys(range(0xC01, 0xC0E), self.attribute_chip))
        self.wd76c10 = dict(WD76C10_REGS) if WD76C10_UNLOCK in rom else {}
        self.wd76c10_open, self.wd76c10_toggle = False, 0  # (FC72h: bit 15 flips at each read)
        # the device with the PAM registers and DRAM rows of a host that is not device 0
        # (BOOT_CHIPSETS): its configuration address
        self.far_host = next(
            (
                0x80000000 | dev << 11 | fn << 8
                for (dev, fn), c in self.pci_devices.items()
                if c[0:4] in (b"\x86\x80\x86\x04", b"\x86\x80\xc5\x84")
            ),
            0,
        )
        if self.far_host:
            self.pci_used = True
        if self.pci_devices.get((14, 0), b"")[0:4] == b"\x86\x80\x84\x04":  # (AP450GX, see there)
            self.board_chips.update(megaplex.ap450gx_bus())
        # the 82378/82379 SIO's BIOS timer: a 16-bit count at the I/O base in 80h-81h (78h
        # after a reset, bit 0 enables it), 1 MHz down to 0, where it stays
        self.sio_bridge = next(
            (c for c in self.pci_devices.values() if c[0:4] == b"\x86\x80\x84\x04"), None
        )
        self.sio_timer = 0
        if self.sio_bridge is not None:
            self.sio_bridge[0x80] = 0x78
        self.nx450 = self.pci_devices.get((16, 0), b"")[0:4] == b"\x86\x80\xca\x84"
        if self.champion or self.icl:
            self.uc.hook_add(UC_HOOK_MEM_WRITE, self._mirrored_write, None, self.ram_top, 0xFFFFFFF)
        if self.scamp:
            self.uc.hook_add(UC_HOOK_MEM_WRITE, self._scamp_write, None, 0, 0x1FFF)
        if self.nx450:  # (its shadow registers: see _pci_write)
            self.pam_valid, self.pam_base = True, 0x100
            self.pci_used = True
            self.board_chips.update(megaplex.monitoring())
        if smsc.EEPROM_CODE.search(rom):
            self.board_chips.update(dict.fromkeys((0x370, 0x371), smsc.SuperIO()))
        if siemens.CHIP_CODE.search(full_rom):
            self.board_chips.update(dict.fromkeys(siemens.PORTS, siemens.ServerChip()))
        if necserver.PANEL_CODE.search(full_rom):
            self.board_chips.update(necserver.chips())
        # Acer's "PCI/ISA P54C BIOS" (V50LC, R02-E1): its ALi host bridge shadows through a mask
        # of 16 KB blocks in 4Ch/4Dh and a direction in 4Ah bits 1-2 (read off
        # POST's own use, the ID is a guess)
        # (see VECTRA_BANKS: the four 64 KB banks of the flash and the one shown at the top)
        self.vectra_flash = full_rom if VECTRA_BANKS in full_rom else b""
        self.vectra_lines = 0
        self.ali_shadow: bytearray | None = None
        self.supercore = self.pci_devices.get((0, 0), b"")[0:4] == b"\x04\x10\x05\x00"
        if self.supercore:  # (its shadow registers: see _supercore_write)
            self.pam_base, self.pam_valid = 0x100, True
        if ALI_P54C in rom:
            bridge = bytearray(256)
            bridge[0:4] = bytes([0xB9, 0x10, 0x11, 0x15])
            bridge[8:12] = bytes([0x00, 0x00, 0x06, 0x00])
            self.pci_devices[(0, 0)] = bridge
            self.ali_shadow, self.pam_base, self.pam_valid = bridge, 0x100, True
            # its SMRAM control: 4Fh with the bits of the M1521's 48h, by POST's use too (7: it
            # tests B0000-BFFFF as SMRAM and unpacks its handler there, 5: closed again)
            self.aladdin_smram = 0x4F
        self.pam_off_pending = False
        # PAM given up for a chipset the bot does not know (_pam_off): with keep_rom set the
        # blocks whose shadow RAM was never opened stay ROM, as on the board (Acer
        # V62XC0S1's memory test would otherwise clear its own BIOS; for all
        # families it cost 12 boards)
        self.pam_gone, self.keep_rom = False, False
        self.prefetched = None  # (address, bytes as fetched, bytes of the view beneath them)
        self.hw_keys, self.hw_keys_when, self.irq_hook, self.pic_mask = [], b"", None, 0xFF
        self.hw_keys_code: int | None = None
        self.pic2_mask = 0xFF
        self.bios_keyboard, self.irq_pending, self.kbc_aux = False, False, False
        self.bootstrap = False  # INT 19h called: the next disk access means booting
        # no disk to boot from: the bootstrap's INT 13h calls fail (drive not ready) instead
        # of ending the run, for BIOSes that offer setup when there is nothing to boot
        # (Quadtel: "F1 ==> Boot , F2 ==> SETUP"); counted, so a retry loop still ends
        self.boot_without_disk, self.boot_failures = False, 0
        self.kbc_reads, self.irq_read_mark = 0, -1  # port 60h reads; IRQ 1 raised for a byte
        self.hw_paced, self.key_wanted, self.hw_prev = False, False, 0
        self.key_wait_blocking = False
        self.protected = [False] * 16
        self.shadow_open = False  # C0000-FFFFF is RAM as after POST, whatever the chipset says
        self.uc.hook_add(UC_HOOK_MEM_WRITE_PROT, self._shadow_write, None, SHADOW_BASE, 0xFFFFF)
        # (the ROM below 4 GB: see _flash_write)
        self.flash_unlocked, self.flash_program = False, False
        self.uc.mem_protect(0xFFF00000, 0x100000, UC_PROT_READ | UC_PROT_EXEC)
        self.uc.hook_add(UC_HOOK_MEM_WRITE_PROT, self._flash_write, None, 0xFFF00000, 0xFFFFFFFF)
        if self.k7_mtrr:
            self.uc.hook_add(UC_HOOK_MEM_WRITE, self._k7_video, None, 0xA0000, 0xBFFFF)
        if self.k7_mtrr:  # the reset vector: where the boot block goes on in the shadow copy
            self.uc.hook_add(
                UC_HOOK_BLOCK, lambda uc, a, sz, u: self._k7_poll(), None, 0xFFFF0, 0xFFFF0
            )
            self._protect()
        # No chipset found and nothing packed in the ROM (an ISA board's plain BIOS): E0000-
        # FFFFF stays ROM, writes there are lost (FIC 486-VAL's Award 4.20 runs over a few
        # data bytes that add to [bx+si] with DS in F000, then fails its ROM checksum)
        # (only Award's: Acer's own BIOS keeps data there, its video type went to CGA;
        # the AMI Q&A setup's and old Phoenix's write over F0000-FFFFF too, so that half is
        # shadow RAM for them: Armas 386DX's memory test, DEC DECpc 400 MT)
        isa_plain = (
            not self.pci_devices
            and len(rom) <= 0x20000
            and b"-lh5-" not in rom
            and b"AMIBIOSC" not in rom
        )
        f_half = isa_plain and (
            # (not PhoenixBIOS 4.0, BCPSYS: its text setups lost their pages so)
            (b"Phoenix Technologies" in rom and b"BCPSYS" not in rom)
            or (b"SETUP or DIAGS (1/2)?" in rom and b"Are these options correct" in rom)
        )
        if isa_plain and (b"Award" in rom or f_half):
            self.pam, self.pam_valid, self.pam_base = (
                [0x00, 0x33, 0x33, 0x33, 0x33, 0x00, 0x00],
                True,
                0x100,
            )
            if f_half and b"Award" not in rom:
                self.pam[5] = 0x33
            self.pci_used = True
            self.shadow[:] = self.uc.mem_read(SHADOW_BASE, 0x40000)
            self.shadow_used = [True] * 8 + [False] * 8
            self._protect()
        self.uc.hook_add(UC_HOOK_BLOCK, self._past_segment_end, None, 0x100000, 0xFFFEFFFF)
        self.uc.hook_add(UC_HOOK_INTR, self._intr)
        self.test_regs = [0] * 8  # 486 test registers TR3-TR7 (cache and TLB tests)
        # (IBM's PS/1 2133 of 1994 writes its CPU speed loop to the cache and calls it there)
        self.cached_code = False
        # interrupts answered below that a driver leaves to the ROM instead (INT 12h of a BIOS
        # that keeps 1 KB of the base memory for itself, and whose setup counts it)
        self.rom_services: frozenset[int] = frozenset()
        # the cache lines they reach (tag, data) and their two buffers (_test_register)
        self.cache_lines: dict[int, tuple[int, list[int]]] = {}
        self.cache_fill, self.cache_read = [0] * 4, [0] * 4
        self.uc.hook_add(UC_HOOK_INSN_INVALID, self._invalid)
        self.uc.hook_add(UC_HOOK_INSN, self._in, None, 1, 0, UC_X86_INS_IN)
        self.uc.hook_add(UC_HOOK_INSN, self._out, None, 1, 0, UC_X86_INS_OUT)
        self.cpu_brand = CPU_BRANDS.get(host_id)
        # (a SiS 96x with Phoenix is Fujitsu Siemens' D1875, a socket 478 board)
        self.cpu_p4_signature = host_id in P4_SIGNATURE_HOSTS or self.sis_phoenix
        self.pentium_4 = NORTHWOOD  # (the one cpu_p4_signature means)
        self.msr_patches = self.msr_patches or self.sis_phoenix
        # the processor signature in EDX after a reset, where a driver knows which processors
        # the BIOS expects (AMI's cores of about 1995-2000 look it up in their own table: one
        # they do not list is an unknown CPU, whose internal cache allows write-through only);
        # CPUID 1 then answers it too (their Pentium II code checks the model it was told)
        self.reset_edx: int | None = None
        # a BIOS that knows only AMD processors (Socket A: no "GenuineIntel" in it) gets an
        # Athlon; with Intel's vendor GA-7ZMMH's AMI found no CPU entry and jumped through an
        # index of FFh
        self.cpu_amd = b"AuthenticAMD" in rom + hints and b"GenuineIntel" not in rom + hints
        if self.cpu_amd:
            self.cpu_brand = "AMD Athlon(tm) Processor"
        # one that knows only Cyrix ones (486 boards s08-11, ie18r18) gets such a 486
        self.cpu_cyrix = b"CyrixInstead" in rom + hints and not any(
            vendor in rom + hints for vendor in (b"AuthenticAMD", b"GenuineIntel")
        )
        self.uc.hook_add(UC_HOOK_INSN, self._cpuid, None, 1, 0, UC_X86_INS_CPUID)
        # the time stamp counter (_rdtsc): what the PIT model counted, port 61h refresh
        # reads and timer ticks, as of the last RDTSC
        self.tsc, self.tsc_cycles, self.irq0_ticks = 0, 0, 0
        self.tsc_seen = (0, 0, 0)
        self._hook_rdtsc()

    def _hook_rdtsc(self) -> None:
        """RDTSC answered by _rdtsc (Unicorn's own counter follows the host clock, so every run
        measured another CPU clock). The Python binding has no RDTSC hook of its own: the
        CPUID callback type, which RDTSC's hook shares in Unicorn 2."""
        from unicorn.unicorn_py3.arch import intel  # pylint: disable=import-outside-toplevel

        @intel.uccallback(self.uc, intel.HOOK_INSN_CPUID_CFUNC)  # type: ignore[arg-type]
        def callback(uc: Uc, _key: int) -> int:
            return self._rdtsc(uc)

        self._rdtsc_callback = callback  # (kept alive with the emulator)
        getattr(self.uc, "_Uc__do_hook_add")(
            UC_HOOK_INSN, callback, 1, 0, ctypes.c_int(x86_const.UC_X86_INS_RDTSC)
        )

    def _cpu_hz(self) -> int:
        """The clock of the processor POST sees, by family: the chosen signature's, else an
        Athlon's or a Pentium 4's (Unicorn's own CPU otherwise: as a Pentium 4)."""
        signature = self.reset_edx
        if signature is None:
            return 1_200_000_000 if self.cpu_amd else self.pentium_4.hertz
        family, model = signature >> 8 & 0x0F, signature >> 4 & 0x0F
        if self.cpu_amd:
            return {5: 400_000_000, 6: 1_200_000_000}.get(family, 2_000_000_000)
        if family == 5:
            return 200_000_000
        if family == 6:  # (Pentium Pro/II, III Katmai: 450 MHz, as RCBIOS14's 440BX board
            # takes no more; Coppermine, Tualatin)
            return {7: 450_000_000}.get(
                model, 400_000_000 if model < 7 else 800_000_000 if model < 0x0A else 1_200_000_000
            )
        return 2_400_000_000 if family == 0x0F else 100_000_000

    def _rdtsc(self, uc: Uc) -> int:
        """RDTSC: the counter goes on by the time passed since the last read, at the clock of
        _cpu_hz, plus TSC_STEP. The time is the PIT model's cycles where it counted any (POST
        timing a gate of channel 2 or a latch of channel 0), else port 61h refresh reads and
        timer ticks (a loop on the refresh bit or on the tick count) - not both, as one read of
        port 61h counts for 15 us there and for a few cycles here."""
        cycles, reads, ticks = self.tsc_cycles, self.refresh_reads, self.irq0_ticks
        seen_cycles, seen_reads, seen_ticks = self.tsc_seen
        if cycles > seen_cycles:
            seconds = (cycles - seen_cycles) / 33e6
        else:
            seconds = ((reads - seen_reads) / REFRESH_PER_TICK + ticks - seen_ticks) * TICK_SECONDS
        self.tsc_seen = (cycles, reads, ticks)
        self.tsc += int(seconds * self._cpu_hz()) + TSC_STEP
        uc.reg_write(UC_X86_REG_EAX, self.tsc & 0xFFFFFFFF)
        uc.reg_write(UC_X86_REG_EDX, self.tsc >> 32 & 0xFFFFFFFF)
        return 1

    # --- machine state --------------------------------------------------------------------

    def _init_bda(self) -> None:
        w = self.uc.mem_write
        w(0x410, struct.pack("<H", 0x0021))  # equipment: color 80x25, floppy
        w(0x413, struct.pack("<H", 640))  # base memory KB
        w(0x449, bytes([3]))  # video mode 3
        w(0x44A, struct.pack("<H", COLS))
        w(0x44C, struct.pack("<H", COLS * ROWS * 2))
        w(0x463, struct.pack("<H", 0x3D4))
        w(0x484, bytes([ROWS - 1]))
        w(0x485, struct.pack("<H", 16))
        # every interrupt vector points to an IRET in a free spot (hooked INTs never get there)
        w(0x500, b"\xcf")
        w(0, struct.pack("<HH", 0x500, 0) * 256)

    def _past_segment_end(self, uc: Uc, address: int, size: int, _user: object) -> None:
        # in real mode IP wraps at 64 KB; Unicorn lets it grow, so code that runs through empty
        # memory would go on through all of RAM: stop it there
        if not uc.reg_read(UC_X86_REG_CR0) & 1 and uc.reg_read(UC_X86_REG_EIP) > 0xFFFF:
            self.stopped_reason = (
                f"code ran past the end of segment " f"{uc.reg_read(UC_X86_REG_CS):04X}"
            )
            uc.emu_stop()

    def _open_bus_map(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> bool:
        if access == UC_MEM_FETCH_UNMAPPED:  # running into nowhere: stop (a real CPU would
            self.stopped_reason = f"code ran off into unmapped memory at {addr:X}"  # have wrapped)
            return False
        if 1 << 32 <= addr < 1 << 36:
            # above 4 GB (PSE-36 page tables: tdrca113's AMIBIOS 7 sizes memory there through
            # linear 40000000h): a floating bus, writes go nowhere and reads give FFh
            uc.mmio_map(addr & ~0xFFFFF, 0x100000, _float_read, None, _float_write, None)
            return True
        if not self.ram_top <= addr < 0xFFF00000:
            return False
        if self.icl and 0x4000000 <= addr < 0x80000000:
            # ICL's POST writes to each MB up to 2 GB: one floating area (not 2 GB of memory)
            uc.mmio_map(0x4000000, 0x7C000000, _float_read, None, _float_write, None)
            return True
        uc.mem_map(addr & ~0xFFFFF, 0x100000)  # 1 MB of "nothing"
        return True

    def _advance_ticks(self, ticks: int) -> None:
        count = (struct.unpack("<I", self.uc.mem_read(0x46C, 4))[0] + ticks) % 0x1800B0
        self.uc.mem_write(0x46C, struct.pack("<I", count))
        self.ticks += ticks

    def _buffer_look(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """A look at the key buffer's head pointer: many in a row at an empty buffer, with no
        key on its way, is a program waiting for a key. Not for memory tests that scan RAM
        with string instructions (a 386 Chips & Technologies AMI tests 0-640 KB so before it
        shows anything)."""
        try:
            code = bytes(uc.mem_read(self._code_address(), 4))
        except UcError:
            code = b""
        if code.lstrip(bytes(PREFIXES - {0xF2, 0xF3}))[:1] in (b"\xf2", b"\xf3"):
            return
        head, tail = struct.unpack("<HH", uc.mem_read(0x41A, 4))
        makes = any(b < 0x80 and b not in (0xE0, 0xE1) for b in self.hw_keys)
        if head != tail or any(b not in KBC_REPLIES for b in self.kbc_queue):
            self.buffer_looks = 0
            return
        self.buffer_looks += 1
        if self.buffer_looks >= 50 and makes and not self.key_wanted:  # the next paced key
            self.buffer_looks = 0
            self.key_wanted, self.key_wait_blocking, self.key_idle = True, False, 0
            if self.irq_hook is None:
                self._want_hook("irq_hook")
        elif self.buffer_looks > 5_000 and not makes and not self.stopped_reason:
            self.buffer_looks = 0
            self.stopped_reason = "polling the keyboard"
            uc.emu_stop()

    def _tick_read(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        if addr != 0x46C or self.rtc_frozen:
            return
        try:  # not for memory tests that scan RAM with string instructions (rep scasd,
            # or a plain scasw in a loope: NCR 3315)
            code = bytes(uc.mem_read(self._code_address(), 6))
        except UcError:
            code = b""
        body = code.lstrip(bytes(PREFIXES - {0xF2, 0xF3}))
        if body[:1] in (b"\xf2", b"\xf3") or (body[:1] and 0xA4 <= body[0] <= 0xAF):
            return
        if len(body) >= 2 and body[0] not in (0xA0, 0xA1) and body[1] & 0xC7 != 0x06:
            return  # (through a register, not the tick count's own address: a memory test
            # running over the BIOS data area, Copam PC-501's cmp ax,es:[si])
        self.tick_reads += 1
        count = struct.unpack("<I", uc.mem_read(0x46C, 4))[0]
        # (PhoenixBIOS 4.0 looks once near the end of POST, code A0h, whether it has counted at
        # all: "System timer error", or on an HP Vectra a jump through a wrong table entry)
        if self.tick_reads % 4 == 0 or (count == 0 and self.phoenix_rom):
            count = (count + 1) % 0x1800B0  # one day
            uc.mem_write(0x46C, struct.pack("<I", count))

    def _want_hook(self, name: str) -> None:
        """Add a hook now, or, from inside a callback, right after the current instruction:
        adding a hook makes Unicorn drop its translated code, which must not happen while that
        code runs."""
        if self.in_emulation:
            self.wanted_hooks.add(name)
            self.uc.emu_stop()
        else:
            self._add_hook(name)

    def _add_hook(self, name: str) -> None:
        if getattr(self, name) is not None:
            return
        if name == "pit_hook" and (self.pit_active or self.pit0_timing):
            self.pit_hook = self.uc.hook_add(
                UC_HOOK_BLOCK, self._pit_count, self.hook_generation["pit_hook"]
            )
        elif name == "irq0_hook" and (
            self.irq0_pending
            or self.pit0_short
            or self.rtc_pending
            or (self.fdc_pending and self.fdc_dor & 0x08 and not self.pic_mask & 0x40)
        ):
            self.irq0_hook = self.uc.hook_add(
                UC_HOOK_CODE, self._irq0, self.hook_generation["irq0_hook"]
            )
        elif name == "irq_hook" and (self.hw_keys or self.kbc_queue or self.kbd_tested):
            self.irq_hook = self.uc.hook_add(
                UC_HOOK_BLOCK, self._irq1, self.hook_generation["irq_hook"]
            )
        elif name == "div_guard" and self.div_new:
            for pc in self.div_new:
                self.uc.hook_add(UC_HOOK_CODE, self._div_guard_hook, None, pc, pc)
            self.div_new = []
        elif name == "ali_alias_hook" and self.ali_regs[0x10] == 0xF8:
            self.ali_alias_hook = self.uc.hook_add(
                UC_HOOK_MEM_WRITE, self._ali_low_alias, None, 0, 0x3FFF
            )
        elif name == "aux_hook" and self.kbc_queue and self.kbc_aux:
            self.aux_hook = self.uc.hook_add(
                UC_HOOK_BLOCK, self._aux_irq, self.hook_generation["aux_hook"]
            )
        elif name == "alias_hook" and self.cs_alias:
            self.alias_hook = self.uc.hook_add(
                UC_HOOK_BLOCK, self._alias_left, self.hook_generation["alias_hook"]
            )
        elif name == "dram_hook" and self.dram_saved is not None:
            self.dram_hook = self.uc.hook_add(
                UC_HOOK_MEM_READ,
                self._absent_dram,
                self.hook_generation["dram_hook"],
                0,
                self.dram_hidden - 1,
            )
        elif name == "row_hook" and self.row_aliased:
            self.row_hook = self.uc.hook_add(
                UC_HOOK_MEM_WRITE, self._row_write, self.hook_generation["row_hook"], 0, 0x3FFF
            )
        elif name == "attribute_hook" and self.attribute_chip:
            self.attribute_hook = self.uc.hook_add(
                UC_HOOK_MEM_WRITE, self._attribute_write, self.hook_generation["attribute_hook"]
            )
        else:
            return
        # code translated before (e.g. a wait loop) does not call a new hook: translate again
        _flush_tb(self.uc)

    def _retire(self, name: str) -> None:
        handle = getattr(self, name)
        if handle is not None:
            self.retired_hooks.append(handle)
            setattr(self, name, None)
            self.hook_generation[name] += 1

    def _absent_dram(
        self, uc: Uc, access: int, addr: int, size: int, value: int, generation: int
    ) -> None:
        """A read while DRAM row 0 has size 0: no row is there (the ROM and video areas
        A0000-FFFFF are not DRAM)."""
        if generation == self.hook_generation["dram_hook"] and not 0xA0000 <= addr < 0x100000:
            # (440BX: an empty row reads 0; FSC Xpert 6xxx's AMI takes anything else for a
            # row of the wrong DRAM type and resets to try again, for good)
            uc.mem_write(addr, bytes(size) if self.row_shift == 23 else b"\xff" * size)

    def _attribute_write(
        self, uc: Uc, access: int, addr: int, size: int, value: int, generation: int
    ) -> None:
        """Memory writes that reach the attribute RAM (ATTRIBUTE_RAM) instead of the memory."""
        chip = self.attribute_chip
        if generation != self.hook_generation["attribute_hook"] or chip is None:
            return
        if addr >= 0x10000000:
            return
        if chip.read(0xC01) & 2:
            chip.write(0xC0D, self.attributes[addr >> 15])
        else:
            self.attributes[addr >> 15] = chip.read(0xC0D)
        if addr + size <= self.ram_top:
            self.attribute_saved.setdefault(addr, bytes(uc.mem_read(addr, size)))

    def _attribute_mode(self, mode: int) -> None:
        """0C01h was written: bit 0 is the attribute RAM's access, bit 1 alone its use; bit 2
        opens A20."""
        self.a20_fast = bool(mode & 4)
        self._set_a20(self.a20_kbc or self.a20_fast)
        if mode & 1 and self.attribute_hook is None:
            self._want_hook("attribute_hook")
        elif not mode & 1 and self.attribute_hook is not None:
            for addr, held in self.attribute_saved.items():
                self.uc.mem_write(addr, held)
            self.attribute_saved = {}
            self._park("attribute_hook")
        if mode & 3 == 2:  # POST sizes the banks one after another at address 0; the emulated
            self._dram_row0(self.attributes[0] & 0x70 == 0x70)  # memory is the first one

    def _dram_row0(self, present: bool, end: int | None = None) -> None:
        """AMI's DRAM sizing on the 430FX/HX/VX/TX sets the rows before the one it tests to
        size 0, so that the row starts at address 0. The emulated memory is row 0: while that
        has size 0 the others are tested, which are empty (54TDP: all 8 rows were taken for
        populated ones, 8 x 128 MB). end: only the memory below it is hidden."""
        if not present and self.dram_saved is None:
            self.dram_hidden = self.ram_top if end is None else min(end, self.ram_top)
            self.dram_saved = bytes(self.uc.mem_read(0, self.dram_hidden))
            self._want_hook("dram_hook")
        elif present and self.dram_saved is not None:
            saved, self.dram_saved = self.dram_saved, None
            self.uc.mem_write(0, saved[:0xA0000])
            if len(saved) > 0x100000:
                self.uc.mem_write(0x100000, saved[0x100000:])
            self._park("dram_hook")

    def _remove_retired_hooks(self) -> None:
        if self.retired_hooks:
            # (Unicorn 2.1.4 crashes in hook_del over translated code: Dell Dimension 8200)
            _flush_tb(self.uc)
        for handle in self.retired_hooks:
            self.uc.hook_del(handle)
        self.retired_hooks, self.stale_irq0 = [], 0

    def _park(self, name: str) -> None:
        """Remove a hook from inside a callback: emulation stops and goes on without it."""
        self._retire(name)
        self.wanted_hooks.add("no_hook")
        self.uc.emu_stop()

    def _pit_used(self) -> None:
        self.pit_idle = 0
        if self.pit_parked and self.pit_active and self.pit_hook is None:
            self.pit_parked = False
            self._want_hook("pit_hook")

    def _pit_count(self, uc: Uc, address: int, size: int, generation: int) -> None:
        """Time passing for PIT channel 2: estimated 486 cycles of each code block run while
        its gate is open (cached per block; DIV/MUL count fully, others 2 cycles)."""
        if generation != self.hook_generation["pit_hook"]:
            return
        if not self.pit_active and not self.pit0_timing:  # gate closed: nothing to count; a
            self.pit_idle += 1  # long while closed, the hook goes (opening the gate brings it
            # back). Not in protected mode, where the run could not go on from the right address
            if self.pit_idle > 200_000 and not uc.reg_read(UC_X86_REG_CR0) & 1:
                self.pit_parked = True
                self._park("pit_hook")
            return
        self.pit_idle += 1
        if self.pit_idle > 100_000:
            self.pit0_timing = False  # no latch of channel 0 for long: its timing ends
            if self.pit_active:
                self.pit_parked = True
                self._park("pit_hook")
                return
            self.pit_idle = 0  # the gate is closed: left to the branch above (which keeps
            # the hook in protected mode)
        cycles = self.block_cycles.get((address, size))
        if cycles is None:
            cycles = sum(
                self._insn_cycles(insn.bytes)
                for insn in self.disasm.disasm(bytes(uc.mem_read(address, size)), 0)
            )
            self.block_cycles[(address, size)] = cycles
        self.tsc_cycles += cycles
        if self.pit_active:
            self.pit_cycles += cycles
        if self.pit0_timing:
            self.pit0_cycles += cycles

    @staticmethod
    def _insn_cycles(code: bytes) -> int:
        i = 0
        while i < len(code) - 1 and code[i] in PREFIXES:
            i += 1
        op, reg = code[i], (code[i + 1] >> 3) & 7 if i + 1 < len(code) else 0
        if op in (0xF6, 0xF7) and reg >= 4:  # MUL/IMUL/DIV/IDIV
            return (13, 26, 16, 24)[(reg >= 6) * 2 + (op == 0xF7)]
        return 2

    def _pit0_load(self, byte: int) -> None:
        """A count of one byte written to channel 0 (40h): latches see it count down from
        there (AMI's 1987 POST loads FFh, then CCh, and wants both to have gone down alike:
        BT-1000). A count of two bytes leaves the counter running as before: the clock
        measurements tuned to that read the counter so (Tandon's calibration of a load and
        a latch, 16 times, came out as "C???" with each latch's 25h minimum)."""
        if self.pit0_access == 1:
            self.pit0_count = byte
        elif self.pit0_access == 2:
            self.pit0_count = byte << 8

    def _latch_pit0(self) -> None:
        """Channel 0's count latched, for the next reads of port 40h."""
        # the counter runs while the program looks: each latch sees it further down, by
        # the time the code run since the last latch took (Phoenix 4.04 measures the bus
        # clock with two latches around a loop of BSRs, and divides by the difference)
        elapsed = int((self.pit0_cycles - self.pit0_mark) * self.pit_ticks_per_cycle)
        self.pit0_mark = self.pit0_cycles
        # refresh toggles read since then took their time too, 15 us each, counted
        # twice in mode 3 (square wave: the count goes down by 2 per clock). AMI's 1988
        # POST counts toggles between two latches and wants 2880h-3180h counts: with
        # the cycles alone it saw 68h and beeped its refresh error (EV-1856)
        toggles = self.refresh_reads - self.pit0_refresh_mark
        self.pit0_refresh_mark = self.refresh_reads
        per_tick = 0x20000 if self.pit0_square else 0x10000
        elapsed = max(elapsed, toggles * per_tick // REFRESH_PER_TICK)
        # (at least 25h; the NCR 3315's channel-0 test runs out too soon with that,
        # and old Phoenix and Dell POSTs stall with less: per driver)
        floor = self.pit0_latch_floor
        before = self.pit0_count
        self.pit0_count = (before - max(floor, elapsed)) & 0xFFFF
        if self.pit0_count > before:  # (past zero: the square wave's other half)
            self.pit0_output ^= 1
        self.pit0_latch, self.pit0_read_high = self.pit0_count, False
        if not self.pit0_timing:
            self.pit0_timing = True
            self._want_hook("pit_hook")
        self.pit_idle = 0

    def _pit1_step(self) -> None:
        """Channel 1 a few ticks on (an odd step, so that every value comes round; more of them
        on a slower PC: ncr_setup)."""
        if self.pit1_mode in (2, 3):
            reload = self.pit1_reload or 0x10000
            self.pit1_count = (self.pit1_count - self.pit1_ticks) % reload if reload > 3 else 0
        else:
            self.pit1_count = (self.pit1_count - self.pit1_ticks) & 0xFFFF

    def _pit_value(self) -> int:
        ticks = int(self.pit_cycles * self.pit_ticks_per_cycle)
        reload = self.pit_reload or 0x10000
        if self.pit2_mode in (2, 3) and reload > 2:
            # periodic: back to the count at the end of each period (mode 3 counts by two,
            # twice per period); POST measures the CPU against a short period this way
            # (Phoenix 4.04: count 550h, waits for the reload a number of times)
            step = 2 * ticks if self.pit2_mode == 3 else ticks
            return (reload - step % reload) & 0xFFFF
        return (reload - ticks) % 0x10000

    def _set_a20(self, on: bool) -> None:
        if on != self.a20:
            self.uc.mem_unmap(0x100000, 0x10000)
            self.uc.mem_map_ptr(
                0x100000, 0x10000, UC_PROT_ALL, ctypes.addressof(self._hma if on else self._low)
            )
            self.a20 = on

    @staticmethod
    def _dma_register(port: int) -> tuple[int, int] | None:
        """(controller, register) of a DMA address/count port, else None."""
        if 0x00 <= port <= 0x07:
            return 0, port
        if 0xC0 <= port <= 0xCE and not port & 1:
            return 1, (port - 0xC0) // 2
        return None

    def _dma_access(self, port: int, value: int | None) -> int:
        register = self._dma_register(port)
        assert register is not None
        ctl, reg = register
        high = self.dma_flipflop[ctl]
        self.dma_flipflop[ctl] = not high
        current = self.dma_regs[ctl][reg]
        if value is None:
            return current >> 8 if high else current & 0xFF
        if self.dma_high is not None:
            self.dma_high[register] = 0
        if high:
            self.dma_regs[ctl][reg] = current & 0xFF | (value & 0xFF) << 8
        else:
            self.dma_regs[ctl][reg] = current & 0xFF00 | value & 0xFF
        return 0

    def _dma_request(self, channel: int) -> None:
        """A software DMA request (port 09h) on the first controller: a write transfer (mode
        bits 2-3 01) with no device behind it stores the floating bus, FFh, count + 1 bytes from
        the channel's address (Tulip's Phoenix POST of 1994, cat28f010, checks exactly that,
        "DMA type C snoop write-back error"). Applied between two runs, as memory must not be
        changed from a hook."""
        mode = self.dma_modes[channel]
        if mode >> 2 & 3 != 1 or mode & 0xC0:  # (demand mode only: MR BIOS's block-mode
            return  # requests, 4 bytes per KB from 40000h, then ran into FFh at 4000:2000)
        pages = (0x87, 0x83, 0x81, 0x82)  # channels 0-3
        start = self.dma_regs[0][2 * channel]
        length = self.dma_regs[0][2 * channel + 1] + 1
        if mode & 0x20:  # address decrement
            start -= length - 1
        start = self.dma_pages[pages[channel] - 0x80] << 16 | max(start, 0)
        end = start + length
        if end <= 0xA0000 or 0x100000 <= start and end <= self.ram_top:  # (RAM only)
            self.mem_writes.append((start, b"\xff" * length))
            self.uc.emu_stop()  # _go fills it and continues right after this instruction

    def _pci_option_rom(self, vendor: int, device: int) -> bytes:
        """The VGA stub as the card's expansion ROM: with a PCI data structure ("PCIR"), so
        the BIOS copies it to C0000 and runs it."""
        rom = bytearray(self.uc.mem_read(0xC0000, 0x8000))
        # the entry (3) jumps to 50h: INT 10h is pointed into this ROM and mode 3 is set
        # (clearing the screen), as a real VGA BIOS does. The handler at 40h passes the call
        # on with INT 10h, which the emulator answers, for callers using PUSHF / CALL FAR.
        rom[3:6] = b"\xe9\x4a\x00"  # JMP 0050h
        rom[0x40:0x43] = b"\xcd\x10\xcf"  # INT 10h / IRET
        rom[0x50:0x66] = bytes(
            [
                0x1E,
                0x31,
                0xC0,
                0x8E,
                0xD8,
                0xC7,
                0x06,
                0x40,
                0x00,
                0x40,
                0x00,
                0x8C,
                0x0E,
                0x42,
                0x00,
                0x1F,
                0xB8,
                0x03,
                0x00,
                0xCD,
                0x10,
                0xCB,
            ]
        )
        pcir = 0x7FC0
        rom[0x18:0x1A] = struct.pack("<H", pcir)
        rom[pcir : pcir + 0x18] = (
            b"PCIR"
            + struct.pack("<HHHHB", vendor, device, 0, 0x18, 0)
            + bytes([0x00, 0x00, 0x03])
            + struct.pack("<HHBBH", 0x40, 0, 0, 0x80, 0)
        )
        rom[0x7FFF] = 0
        rom[0x7FFF] = -sum(rom) & 0xFF
        return bytes(rom)

    @staticmethod
    def _aladdin_pro_pam(host: bytearray) -> list[int]:
        """The M1621's shadow RAM (CR_MPAM, 84h-87h, M1621 datasheet 1621ds10): two bits per
        16 KB from bit 4 (read, write) for C0000-EFFFF, F0000-FFFFF in bits 28-29."""
        mpam = int.from_bytes(bytes(host[0x84:0x88]), "little")
        pam = [(mpam >> 28 & 3) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= (mpam >> 4 + 2 * b & 3) << 4 * (b & 1)
        return pam

    @staticmethod
    def _aladdin_pam(host: bytearray, base: int = 0x56) -> list[int]:
        """The M1541's shadow RAM as PAM bits (0 read, 1 write): one bit per 16 KB from C0000
        in 56h-57h (reads from RAM) and 58h-59h (writes to RAM) - the M1531's from 4Ch;
        F0000-FFFFF, one block in the PAM model, reads RAM when all its four bits are set,
        writes when any is."""
        reads = host[base] | host[base + 1] << 8
        writes = host[base + 2] | host[base + 3] << 8
        f_read = reads >> 12 == 0xF
        pam = [((1 if f_read else 0) | (2 if writes >> 12 else 0)) << 4] + [0] * 6
        for b in range(12):
            bits = (reads >> b & 1) | (writes >> b & 1) << 1
            pam[1 + b // 2] |= bits << 4 * (b & 1)
        return pam

    @staticmethod
    def _sis501_pam(cfg: bytearray) -> bytes:
        """SiS 5501 shadow RAM as Intel's PAM (from 86Box's sis_85c50x.c): 53h bit 6 reads it,
        bit 5 write-protects it, for F0000-FFFFF and for the 16 KB blocks switched on in 54h
        (E0000), 55h (D0000) and 56h (C0000), bit 7 the lowest. The boot block writes DFh to
        53h, copies the runtime BIOS and writes FFh."""
        bits = (1 if cfg[0x53] & 0x40 else 0) | (0 if cfg[0x53] & 0x20 else 2)
        pam = bytearray([bits << 4]) + bytearray(6)
        for b in range(12):
            if cfg[0x56 - b // 4] & 0x80 >> b % 4:
                pam[1 + b // 2] |= bits << 4 * (b & 1)
        return bytes(pam)

    def _ali_pam(self, cfg: bytearray) -> bytes:
        """pam[] from the mask (4Ch/4Dh, a bit per 16 KB block from C0000, the high nibble for
        F0000-FFFFF as one) and the direction (4Ah: bit 1 reads RAM, bit 2 writes it)."""
        mode, pam = cfg[0x4A] >> 1 & 3, bytearray(7)
        for block in range(12):
            on = cfg[0x4C + (block >> 3)] >> (block & 7) & 1
            pam[1 + block // 2] |= (mode if on else 0) << 4 * (block & 1)
        pam[0] = (mode if cfg[0x4D] >> 4 else 0) << 4
        return bytes(pam)

    def _supercore_write(self, host: bytearray, reg: int, size: int) -> None:
        """VLSI VL82C591 (the registers as in 86Box's vl82c59x.c): 66h to 69h are the shadow
        RAM of C0000, D0000, E0000 and F0000, two bits for each 16 KB, bit 0 writes and bit 1
        reads it. The memory is bank 0: 5Ch bit 0 turns it on, 58h bits 0-1 and 3 are its size."""
        if reg <= 0x69 and 0x65 < reg + size:

            def bits(b: int) -> int:  # (PAM order: bit 0 reads, bit 1 writes)
                pair = host[0x66 + b // 4] >> 2 * (b % 4)
                return (pair >> 1 & 1) | (pair & 1) << 1

            pam = [(bits(12) & bits(13) & bits(14) & bits(15)) << 4] + [0] * 6
            for b in range(12):
                pam[1 + b // 2] |= bits(b) << 4 * (b & 1)
            self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), pam))
        if reg <= 0x5C and 0x57 < reg + size:
            on = bool(host[0x5C] & 1)
            top = 0x200000 << 2 * (host[0x58] & 3) + (host[0x58] >> 3 & 1)
            self._dram_row0(on)
            self.row_aliased = top if on and top > self.ram_top else 0

    def _serverworks_shadow(self, value: int) -> None:
        """ServerWorks CNB20 host register 73h: high nibble F0000-FFFFF, low nibble E0000-EFFFF,
        bits 3/1 read the RAM, bits 2/0 write it. Read off the BIOS's own F0h, A0h, AFh, AAh, FAh
        sequence around its copies: the datasheets are not public."""

        def bits(nibble: int) -> int:
            return (1 if nibble & 0xA else 0) | (2 if nibble & 5 else 0)

        low = bits(value & 15) * 0x11
        pam = [bits(value >> 4) << 4, 0, 0, 0, 0, low, low]
        self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))

    def _flash_bank(self) -> None:
        """Which parts of a 256 KB flash E0000-FFFFF shows, by its address lines A17/A16.
        ALi M1533/M1543 6Dh bits 1-0 for E0000-EFFFF: 00 (reset) 1/0, 01 0/1, 1x 0/0 (r01-f1f2's
        POST copies the code for F000:C000 from 01). acer_flash: a general purpose output turns
        A17 over for both, POST unpacks the setup from F000:0000 that way: the M7101's GPO 19
        (C2h bit 3, the pin that is also BIOSA17; 58r1f3), GP16 of SMSC's FDC37C93x Super I/O
        (register 1 bit 6 behind EAh/EBh; acr33000, Acer V65), or the PIIX4's GPO 0, high
        after a reset (fts-d1153)."""
        e000, a17 = 0x20000, bool(self.sio_gp1 & 0x40) or self.piix4_gpo0_low
        for cfg in self.pci_devices.values():
            if cfg[0:4] in (b"\xb9\x10\x33\x15", b"\xb9\x10\x43\x15"):
                e000 = (0x20000, 0x10000, 0, 0)[cfg[0x6D] & 3]
            elif cfg[0:4] == b"\xb9\x10\x01\x71" and self.acer_flash:
                a17 = a17 or bool(cfg[0xC2] & 8)
        f000 = 0x30000
        if a17:
            e000, f000 = e000 ^ 0x20000, f000 ^ 0x20000
        rom = self.acc_rom
        shown = rom[e000 : e000 + 0x10000] + rom[f000 : f000 + 0x10000]
        if self.rom_view[0x20000:] == shown:
            return
        view = self.rom_view[:0x20000] + shown
        self._shadow_change(lambda: setattr(self, "rom_view", view))
        self.rom_dirty.update(range(8, 16))

    def show_flash_half(self, upper: bool) -> None:
        """Which half of a 256 KB flash E0000-FFFFF shows where no shadow RAM is: its upper one
        (as after a reset) or its lower one (for a board's own switch of A17, from its port)."""
        shown = self.acc_rom[0x20000:] if upper else self.acc_rom[:0x20000]
        if self.rom_view[0x20000:] != shown:
            view = self.rom_view[:0x20000] + shown
            self._shadow_change(lambda: setattr(self, "rom_view", view))
            self.rom_dirty.update(range(8, 16))

    def keep_e000_rom(self) -> None:
        """E0000-E7FFF is ROM on this board (its video BIOS), not the RAM that boards without
        PCI get there by default."""
        self.pam[5] = 0
        self._protect()

    def cache_as_ram(self, invalidate: Iterable[int]) -> None:
        """For a boot block that has its stack in the CPU's cache until the memory works: it
        marks a part of the ROM as write-back in the fixed-range MTRRs, reads it into the cache
        and stops the cache from taking up more (CR0 bit 30). Writes there stay in the cache
        then, until the INVD instructions at these addresses drop them."""
        self.under_cache = {}
        for at in invalidate:
            self.uc.hook_add(UC_HOOK_CODE, self._invd, None, at, at)

    def _cached_write(self, addr: int, size: int, value: int) -> bool:
        """A write to a ROM address that stays in the cache (see cache_as_ram)."""
        if self.under_cache is None or not self.uc.reg_read(UC_X86_REG_CR0) & CR0_CD:
            return False
        page = addr >> 12
        if self.uc.msr_read(0x268 + (page - 0xC0) // 8) >> 8 * (page % 8) & 0xFF != MTRR_WRITE_BACK:
            return False
        if page not in self.under_cache:
            self.under_cache[page] = bytes(self.uc.mem_read(page << 12, 0x1000))
        self.uc.mem_write(addr, (value & ((1 << 8 * size) - 1)).to_bytes(size, "little"))
        return True

    def _invd(self, uc: Uc, addr: int, _size: int, _user: object) -> None:
        """INVD (if the instruction is one: the addresses may show something else by now)."""
        if self.under_cache and bytes(uc.mem_read(addr, 2)) == b"\x0f\x08":
            for page, rom in self.under_cache.items():
                uc.mem_write(page << 12, rom)
            self.under_cache.clear()

    def _logic_chip_page(self, page: int) -> None:
        """The 32 KB flash page at E8000-EFFFF (LOGIC_CHIP_F0)."""
        shown = self.acc_rom[(page & 7) * 0x8000 :][:0x8000]
        view = self.rom_view[:0x28000] + shown + self.rom_view[0x30000:]
        self._shadow_change(lambda: setattr(self, "rom_view", view))
        self.rom_dirty.update((10, 11))

    def _esc_flash(self) -> None:
        """The ESC's BIOS chip select register (42h) opens E0000-EFFFF: the first 64 KB of a
        256 KB flash, the code that sets the memory up (flashm9c jumps to E000:0004)."""
        view = self.rom_view[:0x20000] + self.acc_rom[:0x10000] + self.rom_view[0x30000:]
        self._shadow_change(lambda: setattr(self, "rom_view", view))
        self.rom_dirty.update(range(8, 12))

    def _e0_shadow(self, value: int) -> None:
        """Hippo DCA2 (OPTi 82C895, AMI 12/15/93), port E0h bit 0: clear reads E0000-FFFFF from
        the ROM and writes the RAM, set reads the RAM. POST clears it, copies the ROM and
        later the unpacked runtime BIOS there and sets it; the OPTi's own bit for F0000 (22h
        bit 7) stays on the ROM."""
        old, self.e0_latch = self.e0_latch, value

        def shadow_on() -> None:
            both = 1 if value & 1 else 2
            self.pam[0], self.pam[5], self.pam[6] = both << 4, both * 0x11, both * 0x11
            self.pci_used = True

        if old is None or (old ^ value) & 1 or not self.pci_used:
            self._shadow_change(shadow_on)

    def _kbc_half(self, upper: bool) -> None:
        """The keyboard controller's line P13 (AMI's commands B3h low, BBh high) as the flash's
        top address line: the boot block, copied to RAM, sets it low, adds up the runtime BIOS
        then at F0000-FFFFF and starts it; high again it runs its recovery from a floppy
        (Supermicro, AMIBIOS 10/10/94)."""
        half = self.kbc_halves[0x10000:] if upper else self.kbc_halves[:0x10000]
        if self.rom_view[0x30000:] != half:
            view = self.rom_view[:0x30000] + half
            self._shadow_change(lambda: setattr(self, "rom_view", view))
            self.rom_dirty.update(range(12, 16))

    def _flash_half(self, value: int) -> None:
        """Port 94h: bit 3 clear shows the lower half of the flash chip at F0000-FFFFF. POST
        looks for the chip's ID there and copies its setup out of it, both from RAM."""
        changed, self.port94 = (self.port94 ^ value) & 8, value
        if not changed:
            return
        shown, self.flash_half = self.flash_half, self.rom_view[0x30000:]
        self.rom_view = self.rom_view[:0x30000] + shown
        for block in range(12, 16):
            if not self._reads_ram(block):
                at = block * 0x4000
                self.uc.mem_write(SHADOW_BASE + at, self.rom_view[at : at + 0x4000])
        # (flushed outside this hook: it runs from RAM that is written again the next time,
        # and Unicorn crashed on that write after a flush in here)
        self.flush_pending = True
        self.uc.emu_stop()

    def _hp_write(self, value: int) -> None:
        """A register of HP's chip: they read back. 12h bit 6 (Vectra XM 5/xxx) or bit 7 (Vectra
        with a Pentium Pro) drives the top address line of the 256 KB flash: POST looks for its
        packed modules in the upper half's copy in RAM, then sets the bit and looks for the rest
        from FFFE0000h on, and searched the whole address space when it met the upper half
        again. (The view below 1 MB, which it does not use meanwhile, is left as it is.)"""
        self.hp_regs[self.hp_index] = value
        if self.hp_index != 0x12 or not self.hp_flash:
            return
        lower = value & 0xC0 != 0
        if lower != self.hp_lower:
            self.hp_lower = lower
            half = self.hp_flash[:0x20000] if lower else self.hp_flash[0x20000:]
            self.mem_writes.append((0xFFFE0000, half))
            self.uc.emu_stop()  # (_go writes it and continues right after this instruction)

    def _flash_pins(self, bank: int) -> None:
        """The flash's top address lines (FLASH_BANK_PORT, FLASH_BANK_PCI; acer_flash_512: Acer's
        POST unpacks its SMM handler from F000:6100 of bank 2): another 128 KB of it at
        E0000-FFFFF, where no shadow RAM is shown, and below 4 GB."""
        bank &= len(self.bank_flash) // 0x20000 - 1
        if bank == self.bank_shown:
            return
        at, self.bank_shown = self.bank_shown * 0x20000, bank
        seen = bytes(self.uc.mem_read(0xFFFE0000, 0x20000))  # (POST writes to it)
        self.bank_flash = self.bank_flash[:at] + seen + self.bank_flash[at + 0x20000 :]
        shown = self.bank_flash[bank * 0x20000 : (bank + 1) * 0x20000]
        self.rom_view = self.rom_view[:0x20000] + shown
        self.uc.mem_write(0xFFFE0000, shown)
        for block in range(8, 16):
            if not (self.shadow_used[block] and self._reads_ram(block)):
                at = block * 0x4000
                self.uc.mem_write(SHADOW_BASE + at, self.rom_view[at : at + 0x4000])
        _flush_tb(self.uc)

    def _a16_switch(self) -> None:
        """Port F000h bit 5 set (A16_SWITCH, once): the ROM's lower 64 KB at F0000, its upper
        64 KB, the boot block, at E0000. Without it the boot block jumps to its own reset
        vector again and POST restarts for ever."""
        self.a16_switch = False
        view = self.rom_view
        self.rom_view = view[:0x20000] + view[0x30000:] + view[0x20000:0x30000]
        for block in range(8, 16):
            if not self._reads_ram(block):
                at = block * 0x4000
                self.uc.mem_write(SHADOW_BASE + at, self.rom_view[at : at + 0x4000])
        _flush_tb(self.uc)

    def no_video_rom(self) -> None:
        """Nothing at C0000 at the start: POST copies the PCI VGA card's ROM there itself."""
        empty = bytes(0x8000)
        self.uc.mem_write(0xC0000, empty)
        at = 0xC0000 - SHADOW_BASE
        self.rom_view = self.rom_view[:at] + empty + self.rom_view[at + 0x8000 :]

    def _font_addr(self, height: int) -> int:
        """Where the video ROM keeps this font: in the emulator's own at FONT_ADDRS. A SiS 6205's
        BIOS, unpacked over it, has its fonts 8x8, 8x14 and 8x16 one behind the other."""
        if self.pci_devices.get((0x13, 0), b"")[0:4] == SIS_6205_AT_13[:4]:
            letters = FONTS[8][0x41 * 8 : 0x44 * 8]  # (ABC)
            at = bytes(self.uc.mem_read(0xC0000, 0x8000)).find(letters) - 0x41 * 8
            if at >= 0:
                return 0xC0000 + at + {8: 0, 14: 0x800, 16: 0x1600}[height]
        if self.svga is not None:  # (the Dimension 5000 puts the card's ROM at C8000)
            return FONT_ADDRS[height] - 0xC0000 + self._video_rom_at()
        return FONT_ADDRS[height]

    def _video_rom_at(self) -> int:
        """Where the plain VGA card's ROM is, which INT 10h points into."""
        segment = int.from_bytes(self.uc.mem_read(0x10 * 4 + 2, 2), "little")
        return segment << 4 if 0xC000 <= segment < 0xE000 else 0xC0000

    def hooking_video_rom(self) -> None:
        """The video ROM that points INT 10h into itself, also behind the shadow RAM: some POSTs
        change the shadow registers of C0000 before they call it."""
        self._video_rom(hook_int10=True)
        at = 0xC0000 - SHADOW_BASE
        shown = bytes(self.uc.mem_read(0xC0000, 0x8000))
        self.rom_view = self.rom_view[:at] + shown + self.rom_view[at + 0x8000 :]

    def _video_rom(self, hook_int10: bool = False) -> None:
        """A VGA card's ROM as POST finds it at C0000 (55AAh, 32 KB, checksum 0): its
        initialisation returns at once, as INT 10h is provided by the emulator; the fonts lie
        in it like in a real one. Some BIOSes stop with a video error without it. hook_int10:
        the initialisation points INT 10h into it (to an INT 10h the emulator answers) and
        sets mode 3, as a real one does (DTK's POST resets the PC while INT 10h still points
        to its dummy IRET; MR BIOS on the other hand does not start its setup then)."""
        rom = bytearray(self.uc.mem_read(0xC0000, 0x8000))
        rom[0:4] = b"\x55\xaa\x40\xcb"  # signature, 64 x 512 bytes, RETF at the entry (3)
        if hook_int10:
            rom[3:6] = b"\xe9\x4a\x00"  # JMP 0050h (as in _pci_option_rom)
            rom[0x40:0x43] = b"\xcd\x10\xcf"  # INT 10h / IRET
            rom[0x50:0x66] = bytes(
                [
                    0x1E,
                    0x31,
                    0xC0,
                    0x8E,
                    0xD8,
                    0xC7,
                    0x06,
                    0x40,
                    0x00,
                    0x40,
                    0x00,
                    0x8C,
                    0x0E,
                    0x42,
                    0x00,
                    0x1F,
                    0xB8,
                    0x03,
                    0x00,
                    0xCD,
                    0x10,
                    0xCB,
                ]
            )
        rom[0x1E:0x22] = b"IBM "  # many BIOSes look for "IBM" here in a VGA ROM
        rom[0x7FFF] = 0
        rom[0x7FFF] = -sum(rom) & 0xFF
        self.uc.mem_write(0xC0000, bytes(rom))

    # --- shadow RAM (PAM) ---------------------------------------------------------------------

    def _pam_bits(self, block: int) -> int:
        """Bit 0: reads from RAM, bit 1: writes to RAM, for 16 KB block 0 (C0000) to 15."""
        if block >= 12:  # F0000-FFFFF: PAM0 bits 4-5
            return self.pam[0] >> 4 & 3
        reg = 1 + block // 2
        return self.pam[reg] >> (4 * (block & 1)) & 3

    def _reads_ram(self, block: int) -> bool:
        """Whether reads in a 16 KB block come from its shadow RAM. A BIOS fills the shadow
        RAM before reading from it, or opens it for reading and writing together; a block that
        is only switched to reading without that keeps showing the ROM (non-Intel chipsets use
        these registers for something else)."""
        bits = self._pam_bits(block)
        return bool(bits & 1) and (self.shadow_used[block] or bool(bits & 2))

    def _set_pam(self, reg: int, value: int) -> None:
        self._shadow_change(lambda: self.pam.__setitem__(reg, value & 0xFF))

    def _shadow_change(self, change: Callable[[], object]) -> None:
        """A change of the shadow registers (from inside an I/O hook): noted, and applied to
        memory between two runs, since Unicorn's memory must not be changed from its hooks."""
        if self.shadow_before is None:
            self.shadow_before = [self._reads_ram(b) for b in range(16)]
        change()
        self.uc.emu_stop()  # _go applies it and continues right after this instruction

    def _apply_shadow(self) -> None:
        """Show ROM or shadow RAM where the reads now come from, and protect what must not be
        written. Called outside emulation."""
        before, self.shadow_before = self.shadow_before, None
        changed = False
        if before is not None:
            for b in range(16):
                start, part = SHADOW_BASE + b * 0x4000, slice(b * 0x4000, (b + 1) * 0x4000)
                old, new = before[b], self._reads_ram(b)
                if old and new and self.shadow_newer[b]:  # written behind a stale view
                    self.uc.mem_write(start, bytes(self.shadow[part]))
                    changed = True
                self.shadow_newer[b] = False
                if b in self.rom_dirty and not old and not new:  # another ROM bank shown
                    self.uc.mem_write(start, self.rom_view[part])
                    changed = True
                if old == new:
                    continue
                changed = True
                if old:  # the RAM contents go out of sight
                    self.shadow[part] = self.uc.mem_read(start, 0x4000)
                elif not self.shadow_used[b]:  # opened for reading and writing: the RAM
                    self.shadow[part] = self.uc.mem_read(start, 0x4000)  # starts as seen
                    self.shadow_used[b] = True
                self.uc.mem_write(start, bytes(self.shadow[part]) if new else self.rom_view[part])
            self.rom_dirty.clear()
        if changed:  # code translated from what was there before must not run again (Tyan
            _flush_tb(self.uc)  # S1563S runs on in F000 while it switches to its shadow)
        self._protect()

    def _protect(self) -> None:
        """Blocks whose visible contents must not change are read-only for the CPU; writes to
        them reach _shadow_write instead (to the RAM behind the ROM, or dropped)."""
        for b in range(16):
            fallback = not self.pci_used and not (self.pam_gone and not self.shadow_used[b])
            # (F0000-FFFFF is the BIOS socket, not general shadow RAM: POST's memory test
            # must not overwrite the ROM on a chipset not modelled, MR BIOS m351, m356)
            # (E0000-EFFFF likewise with protect_e000: ALR 9200's setup looks for its module
            # in the ROM there after POST used that space as RAM, see phoenix_setup)
            socket = self.protect_socket if b >= 12 else self.protect_e000 and b >= 8
            writable = (fallback and not socket) or (self._pam_bits(b) & 3 == 3)
            writable = writable or (self.smram_at_d000 and 4 <= b < 8) or self.shadow_open
            if self.protected[b] == (not writable):
                continue
            self.uc.mem_protect(
                SHADOW_BASE + b * 0x4000,
                0x4000,
                UC_PROT_ALL if writable else UC_PROT_READ | UC_PROT_EXEC,
            )
            self.protected[b] = not writable

    def _k7_poll(self) -> None:
        """The K7's fixed-range MTRRs as shadow RAM settings (read and write per 16 KB block;
        F0000-FFFFF as one, as the PAM model has it)."""
        try:
            values = [self.uc.msr_read(0x268 + i) for i in range(8)]
        except UcError:
            return
        types = b"".join(v.to_bytes(8, "little") for v in values)  # one byte per 4 KB

        def bits(parts: bytes) -> int:  # as PAM bits: 0 read from RAM, 1 write to RAM
            return (1 if any(t & 0x10 for t in parts) else 0) | (
                2 if any(t & 0x08 for t in parts) else 0
            )

        pam = [bits(types[48:64]) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= bits(types[4 * b : 4 * b + 4]) << 4 * (b & 1)
        if pam != list(self.pam):
            self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))

    def _k7_smram(self) -> None:
        """The K7's MTRR for A0000-BFFFF (259h): with RdMem and WrMem set there it is DRAM, which
        is how an Athlon's POST copies its SMM handler (3388-1's went onto the text screen)."""
        try:
            is_open = self.uc.msr_read(0x259) & 0x18181818_18181818 == 0x18181818_18181818
        except UcError:
            return
        if is_open != self.smram_open:
            self.smram_open = is_open
            self.smram_pending = not self.smram_pending
            self.uc.emu_stop()

    def _k7_video(self, uc: Uc, _access: int, addr: int, size: int, value: int, _u: object) -> None:
        """A write to A0000-BFFFF on an Athlon board: the first one after the MTRR was changed
        shows that; it (and what follows until the run stops) is put on the right side then."""
        self._k7_smram()
        if self.smram_pending:
            data = (value & ((1 << 8 * size) - 1)).to_bytes(size, "little")
            self.smram_early.append((addr, bytes(uc.mem_read(addr, size)), data))

    def _acc_rom_window(self, on: bool) -> None:
        """The ROM below 16 MB too, in place of the RAM (register 12h bit 5): the boot block
        copies the BIOS to 120000h from there (s08-11, 18dstn2a: FC0000h or FE0000h up; from
        the empty RAM its checksum was wrong, and it waited for a recovery diskette)."""
        rom = self.acc_rom
        if on == bool(self.acc_hidden) or self.ram_top < 0x1000000:
            return
        at = 0x1000000 - len(rom)
        if on:
            self.acc_hidden = bytes(self.uc.mem_read(at, len(rom)))
        self.uc.mem_write(at, rom if on else self.acc_hidden)
        if not on:
            self.acc_hidden = b""

    def _flash_write(
        self, uc: Uc, _access: int, addr: int, size: int, value: int, _user: object
    ) -> bool:
        """A write to the flash chip below 4 GB. The command cycles of a JEDEC chip (AAh to
        x555h, 55h to x2AAh, a command to x555h) change nothing in it: as data they spoiled
        the ROM that POST copies to RAM (821LR: F0h in a setup module, which then unpacked
        over its own stack). A byte to program, and anything else, is stored."""
        if self.intel_flash:
            if size == 1 and addr >= 0xFFFE0000:
                self._intel_flash_write(addr - 0xFFFE0000, value & 0xFF)
            return True
        if self.firmware_hub is not None:
            if size == 1:
                self.firmware_hub.write(uc, addr, value & 0xFF)
            return True
        data = (value & ((1 << 8 * size) - 1)).to_bytes(size, "little")
        if self.flash_program:
            self.flash_program = False
        elif size == 1 and addr & 0xFFF in (0x555, 0x2AA, 0xAAA) and data[0] in FLASH_COMMANDS:
            self.flash_unlocked = True
            self.flash_program = data[0] == 0xA0
            return True
        elif size == 1 and self.flash_unlocked and data[0] in (0x30, 0xF0):
            if data[0] == 0x30:  # erase this sector (4 KB at least): done when bit 7 reads 1
                uc.mem_write(addr & ~0xFFF, b"\xff" * 0x1000)
            return True  # (F0h: back to reading)
        uc.mem_write(addr, data)
        return True

    def _shadow_write(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> bool:
        if self._cached_write(addr, size, value):
            return True
        if self.k7_mtrr and self.shadow_before is None:
            self._k7_poll()  # (a copy into the shadow RAM right after the MTRRs were set)
        if self.uc.reg_read(UC_X86_REG_CR0) & 1 and self.gp_at is None and self.invalid6 < 8:
            pc = self._code_address()
            if self.uc.mem_read(pc, 1)[0] == 0x2E:  # (the early Award 286 exception test)
                self.gp_at = self.uc.reg_read(UC_X86_REG_EIP)
                self.uc.emu_stop()
                return True
        off = addr - SHADOW_BASE
        block = off // 0x4000
        if self._pam_bits(block) & 2 or self.shadow_before is not None:
            visible = (
                self.shadow_before[block]
                if self.shadow_before is not None
                else self._reads_ram(block)
            )
            if visible and not self.shadow_newer[block]:
                # the CPU sees the RAM itself: the copy kept here catches up first, else
                # _apply_shadow puts an old copy back over it (Soltek SL-KT600 and
                # K7VM333: POST code in E8000 replaced by what was there long before)
                start = SHADOW_BASE + block * 0x4000
                self.shadow[block * 0x4000 : (block + 1) * 0x4000] = self.uc.mem_read(start, 0x4000)
            # writes go to the RAM behind the ROM (also while a change is pending)
            self.shadow[off : off + size] = (value & ((1 << 8 * size) - 1)).to_bytes(size, "little")
            self.shadow_used[block] = True
            self.shadow_newer[block] = True
        elif self.intel_flash and addr >= 0xE0000 and size == 1 and not self._reads_ram(block):
            self._intel_flash_write(addr - 0xE0000, value & 0xFF)
        elif self.amd_flash and addr >= 0xE0000 and size == 1 and not self._reads_ram(block):
            self._amd_flash_write(addr, value & 0xFF)
        return True  # the visible ROM (or read-only RAM) keeps its contents

    def _amd_flash_write(self, addr: int, value: int) -> None:
        """A command cycle of AMD's 256 KB Am29F002T at E0000-FFFFF: AAh to 555h and 55h to
        2AAh of a 2 KB page, then 90h shows the maker and the type; F0h ends that. Viper 809's
        POST looks for its BIOS modules below the sector the type gives for the ESCD. (Sectors
        are not erased or programmed.)"""
        at, before = addr & 0x7FF, self.amd_flash_cycle
        if (at, value) == (0x555, 0xAA):
            self.amd_flash_cycle = 1
            return
        self.amd_flash_cycle = 2 if before == 1 and (at, value) == (0x2AA, 0x55) else 0
        if before == 2 and (at, value) == (0x555, 0x90):
            shown = AMD_FLASH_ID
        elif value == 0xF0:
            shown = self.rom_view[0x20000:0x20002]
        else:
            return
        self.uc.mem_write(0xE0000, shown)

    def _intel_flash_write(self, at: int, value: int) -> None:
        """A command cycle of Intel's 28F001BX-T at an offset in the chip (datasheet 290406),
        or of the twice as large 28F002BX-T at one in its upper half:
        90h shows the maker and the type at its start, 70h the status (ready, no error), FFh its
        contents; 20h and D0h erase a block, 40h or 10h and a byte program it. Only the two
        4 KB parameter blocks change (AMI's POST stores its ESCD in the one at 1D000h and waits
        for the status): the main block and the locked boot block hold the BIOS. (pci58pl
        writes at 0D000h, where its image has code: it may switch A16 for that.)"""

        def show(start: int, data: bytes) -> None:
            """What the CPU reads: below 4 GB, and at E0000-FFFFF where that is not RAM."""
            self.uc.mem_write(0xFFFE0000 + start, data)
            for i, byte in enumerate(data):
                if not self._reads_ram(8 + (start + i >> 14)):
                    self.uc.mem_write(0xE0000 + start + i, bytes([byte]))

        def store(start: int, data: bytes) -> None:
            view = 0x20000 + start
            self.rom_view = self.rom_view[:view] + data + self.rom_view[view + len(data) :]
            show(start, data)

        south = self.pci_devices.get((7, 0), b"")
        if bytes(south[0:4]) in PIIX_IDS and not south[0x4E] & 0x04:
            return  # (writes do not reach the chip: a memory test at F00FA before DRAM is there)
        before, self.intel_flash_command = self.intel_flash_command, value
        if self.intel_flash_shown is not None:  # (the contents again where it showed a register)
            old = self.intel_flash_shown
            show(old, self.rom_view[0x20000 + old : 0x20000 + old + 2])
            self.intel_flash_shown = None
        first, block = (0x18000, 0x2000) if self.intel_flash_2m else (0x1C000, 0x1000)
        shown, parameters = b"", first <= at < first + 2 * block
        if before in (0x10, 0x40):
            self.intel_flash_command, shown = 0, b"\x80"
            if parameters:
                store(at, bytes([self.rom_view[0x20000 + at] & value]))
        elif before == 0x20 and value == 0xD0:
            shown = b"\x80"
            if parameters:
                store(at & -block, b"\xff" * block)
        elif value == 0x70:
            shown = b"\x80"
        elif value == 0x90:
            at, shown = 0, INTEL_FLASH_2M_ID if self.intel_flash_2m else INTEL_FLASH_ID
        if shown:
            show(at, shown)
            self.intel_flash_shown = at

    def _pci_config(self) -> bytearray | None:
        """Configuration space addressed through port CF8h (bus 0 only, but for the M1561's
        graphics), None if no device."""
        if self.artx_vga is not None and self.pci_addr & 0x80FFFF00 == 0x80010000:
            return self.artx_vga
        if not self.pci_addr & 0x80000000 or self.pci_addr >> 16 & 0xFF:
            return None
        slot, function = self.pci_addr >> 11 & 0x1F, self.pci_addr >> 8 & 7
        if (
            slot == 31
            and (31, 0) not in self.pci_devices
            and bytes(self.pci_devices.get((7, 0), b"")[0:2]) == b"\x86\x80"
        ):
            slot = 7  # (Phoenix 4.0 of the Tyan 440BX boards sets its PIIX4 up at device 31,
            # where ICHs sit, and resets the CPU when nothing answers)
        return self.pci_devices.get((slot, function))

    def _pci_write(self, port: int, size: int, value: int) -> None:
        """A configuration write; the I/O bases read from configuration space (io_bases) are
        looked up again only when the device's registers changed (WinBIOS 951025 writes the
        same values 36 million times: each forced the power management bases to be found
        again on every OUT)."""
        cfg = self._pci_config()
        before = bytes(cfg) if cfg is not None else None
        self._pci_write_config(port, size, value)
        if before is not None and cfg is not None and cfg != before:
            self.io_bases.clear()

    def _reset_control(self, value: int) -> None:
        """A write to a reset control register: bit 2 resets, hard with bit 1. The run ends
        there, unless the driver has some resets done in place (cf9_resets_in_place)."""
        if not value & 4:
            return
        if not self.cf9_resets_in_place:
            self.stopped_reason = "reset"
            raise Stop()
        self.cf9_resets_in_place -= 1
        self.reset_control = value & 0xFF
        self.cpu_reset_pending = True
        if value & 2:
            self._hard_reset()
        self.uc.emu_stop()

    def _hard_reset(self) -> None:
        """What a hard reset does to the chipset, where a POST looks for it."""
        self.kbc_command_byte &= ~0x04  # the 8042 too: a cold start for POST
        if self.dell_server and 0xF0 in self.board_chips:
            self.board_chips[0xF0].write(0xF0, 0)  # (see dell_server)
        if self.power_on_pci is not None:
            for slot, registers in self.power_on_pci.items():
                kept = {r: self.pci_devices[slot][r] for r in ICH_RTC_WELL if slot == (31, 0)}
                self.pci_devices[slot][:] = registers
                for register, value in kept.items():  # (these the battery keeps)
                    self.pci_devices[slot][register] = value
            self.io_bases.clear()
            self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytes(7)))
        if self.logic_chip:
            # and the 430HX's shadow registers: the boot block unpacks the BIOS again
            self._logic_chip_page(5)
            self.pci_devices[0, 0][0x59:0x60] = bytes(7)
            self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytes(7)))
        if (isa := self.pci_devices.get((7, 0))) is not None:
            isa[0x4E] = PIIX_XBCS.get(int.from_bytes(isa[2:4], "little"), isa[0x4E])
        pb = self.pci_devices.get((25, 0))
        if pb is not None and pb[0:4] == b"\x86\x80\xc4\x84":
            # 82454GX: a hard reset takes the configuration values set in B0h-B1h over into
            # the captured ones, B4h-B5h (AP450GX resets until they agree)
            pb[0xB4:0xB6] = pb[0xB0:0xB2]
            # and it ends the memory controller's shadowing: the boot block runs again
            self.pci_devices[20, 0][0x59:0x60] = b"\x03" + bytes(6)
            self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytes(7)))

    def _pci_write_config(self, port: int, size: int, value: int) -> None:
        reg = (self.pci_addr & 0xFC) + (port - 0xCFC)
        if self.pci_addr >> 16 == 0x8000:
            slot = self.pci_addr >> 11 & 0x1F, self.pci_addr >> 8 & 7
            self.pci_written.setdefault(slot, set()).update(range(reg, reg + size))
        cfg = self._pci_config()
        if cfg is not None:
            device = int.from_bytes(bytes(cfg[2:4]), "little")
            straps, clearing = STRAPS.get(device, {}), SELF_CLEARING.get(device, {})
            was46, was47 = cfg[0x46], cfg[0x47]
            for i in range(size):  # IDs, class and header type are read-only
                if reg + i < 0x100 and not (reg + i < 4 or 8 <= reg + i < 12 or reg + i == 0x0E):
                    byte = value >> (8 * i) & 0xFF
                    if reg + i in straps:  # and straps
                        mask, fixed = straps[reg + i]
                        byte = byte & ~mask | fixed
                    cfg[reg + i] = byte & ~clearing.get(reg + i, 0)
            if (
                0x10 <= reg < 0x28
                and not cfg[0x0E] & 0x7F
                or (0x10 <= reg < 0x18 and cfg[0x0E] & 0x7F == 1)
            ):  # BARs of an ordinary
                # device, or the two of a PCI-to-PCI bridge (VIA's AGP bridge: kept as written,
                # FFFFFFFFh made TriGem Santa Fe's Phoenix allocate with a 2-byte alignment)
                bar = reg & ~3
                mask = PCI_BARS.get(int.from_bytes(bytes(cfg[2:4]), "little"), {}).get(bar, 0)
                stored = int.from_bytes(bytes(cfg[bar : bar + 4]), "little")
                kept = (stored & mask & ~0xF) | (mask & (1 if mask & 1 else 0xF)) if mask else 0
                cfg[bar : bar + 4] = kept.to_bytes(4, "little")
            if 0x30 <= reg < 0x34 and not cfg[0x0E] & 0x7F:  # expansion ROM: size and enable
                mask = PCI_BARS.get(int.from_bytes(bytes(cfg[2:4]), "little"), {}).get(0x30, 0)
                stored = int.from_bytes(bytes(cfg[0x30:0x34]), "little")
                cfg[0x30:0x34] = ((stored & mask) | (stored & 1) if mask else 0).to_bytes(
                    4, "little"
                )
            key = (self.pci_addr >> 11 & 0x1F, self.pci_addr >> 8 & 7)
            if self.aladdin_v and key == (0, 0):
                for at in M1541_PLLS:
                    if reg <= at < reg + size:
                        stage = cfg[at] & 0x7F
                        cfg[at] = stage | (0x80 if stage in M1541_AHEAD else 0)
            if device == 0xFFFF and reg <= 0x45 < reg + size:
                self._flash_pins(cfg[0x45] >> 3 & 3)
            if (
                (device in (0x7120, 0x7122, 0x7124) or device == 0x2500 and self.rdram is None)
                and reg <= 0x96 < reg + size
                and value >> 8 * (0x96 - reg) & 0x80
            ):
                # the 810's command register 94h: bit 23 starts a command (and clears), the
                # command in bits 12-15, its status in 90h: 1 sets bits 5 and 4 (done), 0
                # clears bit 5 (Gigabyte's 810 Hi-Flex boards: 6CMC7, 6CXC7 wait for them)
                if cfg[0x95] >> 4 == 1:
                    cfg[0x90] |= 0x30
                elif cfg[0x95] >> 4 == 0:
                    cfg[0x90] &= 0xDF
            if (
                self.rdram is not None
                and key == (0, 0)
                and reg <= 0x96 < reg + size
                and value >> 8 * (0x96 - reg) & 0x80
            ):
                ricm, drd = struct.unpack("<II", cfg[0x94:0x98] + cfg[0x90:0x94])
                cfg[0x90:0x94] = struct.pack("<I", self.rdram.command(ricm, drd))
            smram = SMRAM_REGS.get(device) if key == (0, 0) else None
            if device in I810_HOSTS and reg <= 0x70 < reg + size:
                # the 810's own SMRAM control (70h bits 3-2, 01: A0000-BFFFF is DRAM for code
                # outside SMM; Fujitsu-Siemens D1185's Phoenix copies code there and calls it)
                smram = 0x70
                is_open = cfg[0x70] >> 2 & 3 == 1
            elif device in SIS_MUTIOL_HOSTS and key == (0, 0):
                # SiS: 6Ah bit 4 opens the SMRAM (SiS 620 datasheet), bits 7-5 where it is: all
                # set for A0000-BFFFF (P4S61's POST opens it so for its handler at B8000)
                smram = 0x6A
                is_open = cfg[0x6A] >> 4 == 0xF
            elif self.sis630 and key == (0, 0) and reg <= 0x6A < reg + size:
                # SiS 630: its datasheet names 6Ah alone, the SiS 620's describes it: bit 4
                # opens the SMRAM, bits 7-6 (11) have it at A0000-AFFFF (ec41e0's POST copies
                # its handler to A8000 so)
                smram, is_open = 0x6A, cfg[0x6A] & 0xD0 == 0xD0
            elif self.aladdin_pro and key == (0, 0) and reg <= 0x83 < reg + size:
                # M1621: A0000-BFFFF read (bit 7) and write (6) from DRAM, open (5-4: 01) to
                # code outside SMM (v80m2f1's SMM handler went onto the text screen)
                smram, is_open = 0x83, cfg[0x83] & 0xF0 == 0xD0
            elif self.aladdin_smram and key == (0, 0) and reg <= self.aladdin_smram < reg + size:
                # M1521/M1531/M1541: SMRAM on (bit 0) and open to code outside SMM (1), seen at
                # A0000-BFFFF (3-2: 01) or its B0000 half at D0000 (00)
                smram = self.aladdin_smram
                region = cfg[smram] & 0x0F
                is_open = region == 7
                if (region == 3) != self.smram_at_d000:
                    self.smram_at_d000 = not self.smram_at_d000
                    self.smram_d000_pending = not self.smram_d000_pending
                    self.uc.emu_stop()
            elif key == (0, 0) and self.via_shadow and reg <= 0x63 < reg + size:
                # VIA: 63h bits 1-0, 01: open to code outside SMM (dx34r111's POST does so for
                # its handler at A8000)
                smram, is_open = 0x63, cfg[0x63] & 3 == 1
            elif key == (16, 0) and self.nx450 and reg <= 0x6F < reg + size:
                # 450NX: SMRAM on (6Fh bit 7) and open to all accesses (bit 2)
                smram, is_open = 0x6F, cfg[0x6F] & 0x84 == 0x84
            else:
                is_open = smram is not None and bool(cfg[smram] & 0x40)
            if smram is not None and reg <= smram < reg + size and is_open != self.smram_open:
                # opened or closed: applied between two runs (Top Star TM-845GL's AMI wrote its
                # SMM handler into the text screen at B8000)
                self.smram_open = not self.smram_open
                if self.smm_outside is None:  # (in SMM it is in view anyway)
                    self.smram_pending = not self.smram_pending
                    self.uc.emu_stop()
            if (
                device in (0x0586, 0x0596)
                and reg <= 0x47 < reg + size
                and cfg[0x47] & 1
                and not was47 & 1
            ):
                # VIA 82C586/596, ISA function 47h bit 0: resets the CPU (PCChips M768VMR's
                # AMI does so after setting the CPU up in the CMOS, at POST code CBh, and
                # waits in a loop). Not the 686: its boards set the
                # bit on every start (PCChips M754, M92)
                cfg[0x47] &= 0xFE
                self.stopped_reason = "reset"
                raise Stop()
            if (
                key == (1, 0)
                and self.pci_devices.get((0, 0), b"")[2:4] == b"\x30\x07"
                and reg <= 0x46 < reg + size
                and cfg[0x46] & 0xC0 == 0xC0
                and was46 & 0xC0 != 0xC0
            ):
                # SiS 730: device 1 (the LPC bridge on the board) register 46h, bits 6-7 set
                # reset the machine (810-bios's AMI clears CMOS 0Eh, writes 31h there, then
                # sets them again and again, waiting for the reset)
                cfg[0x46] &= 0x3F
                self.stopped_reason = "reset"
                raise Stop()
            if (
                device in (0x1533, 0x1543)
                and reg <= 0x6D < reg + size
                and len(self.acc_rom) == 0x40000
            ):
                self._flash_bank()
            if self.acer_flash and device == 0x7101 and reg <= 0xC2 < reg + size:
                self._flash_bank()
            chip_bar = CHIP_SMBUS_BAR.get(key) if self.chip_smbus else None
            if chip_bar is not None and chip_bar <= reg + size - 1 and reg <= chip_bar + 1:
                for i in range(size):
                    if chip_bar <= reg + i <= chip_bar + 1:
                        self.chip_smbus_bar[reg + i - chip_bar] = value >> 8 * i & 0xFF
                # (ALi: IOEN and HOSTEN in the low bits)
                self.smbus_base = int.from_bytes(self.chip_smbus_bar, "little") & ~0x0F or None
            if key == (1, 0) and self.sis630 and reg <= 0x75 < reg + size:
                # a SiS 630's SMBus host: in the ACPI space, laid out as the 96x's
                self.smbus_base = (cfg[0x75] << 8) + 0x80 if cfg[0x75] else None
            if self.csb5 and key == (15, 0) and reg <= 0x91 and 0x90 < reg + size:
                # the CSB5's SMBus base
                self.smbus_base = int.from_bytes(bytes(cfg[0x90:0x92]), "little") & 0xFFF0 or None
            smbus_bar = SMBUS_FUNCTIONS.get(key)
            if key == (2, 3) and cfg is not self._piix4_function():
                smbus_bar = None
            if smbus_bar is not None and smbus_bar <= reg + size - 1 and reg <= smbus_bar + 1:
                base = int.from_bytes(bytes(cfg[smbus_bar : smbus_bar + 2]), "little") & 0xFFF0
                self.smbus_base = base or None
            if key == (7, 3) and cfg[0:2] == b"\x06\x11" and 0x80 <= reg + size - 1 and reg <= 0x81:
                # the VT82C596's SMBus base (function 3, 80h; Linux i2c-viapro's SMBBA2): AMI's
                # VIA boards modelled with a 686 set it there (PCChips M768VMR: 5F00h)
                base = int.from_bytes(bytes(cfg[0x80:0x82]), "little") & 0xFFF0
                self.smbus_base = base or None
            if self.aladdin and key == (3, 0) and reg <= 0x7F < reg + size:
                cfg[0x7F] |= ALADDIN_GPI  # (an input: what POST writes does not change it)
            if (
                key == self.m7101_key
                and self.chip_smbus == "m7101"
                and (reg <= 0xE0 < reg + size or reg <= 0x15 and 0x14 < reg + size)
            ):  # the M7101's SMBus base (14h), on with E0h bit 0
                base = int.from_bytes(bytes(cfg[0x14:0x16]), "little") & 0xFFF0
                self.smbus_base = base if base and cfg[0xE0] & 1 else None
        if self.sis496 and (self.pci_addr & 0x80FFFF00) == 0x80002800:  # SiS 85C496 (0:5.0)
            if reg <= 0x45 and 0x44 < reg + size and cfg is not None:
                self._sis496_shadow(cfg[0x44], cfg[0x45])
            return
        if self.umc and (self.pci_addr & 0x80FFFF00) == 0x80008000:  # UMC 8881 (0:10.0)
            if reg <= 0x55 and 0x54 < reg + size and cfg is not None:
                self._umc_shadow(cfg[0x54], cfg[0x55])
            return
        if self.nx450 and (self.pci_addr & 0x80FFFF00) == 0x80008000:  # 450NX MIOC (0:10h.0)
            if reg <= 0x67 and 0x60 < reg + size and cfg is not None:
                mar = bytes(b & 0x33 for b in cfg[0x61:0x68])  # (as the PAM of a 440BX)
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(mar)))
            return
        if self.sis_phoenix and cfg is self.pci_devices[(2, 0)] and reg <= 0x46 < reg + size:
            if cfg[0x46] & 0xC0 == 0xC0:
                # SiS LPC bridge, INIT enable register: bits 6 and 7 together reset the CPU. (That
                # the shadowing ends with it is inferred: POST starts anew from the ROM at E0000.)
                cfg[0x46] &= 0x3F
                self.pci_devices[(0, 0)][0x70:0x74] = bytes(4)
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytes(7)))
                self._reset_control(0x04)
                return
        if cfg is not None and cfg[0:4] == b"\x86\x80\x37\x12" and reg == 0x93:
            # the 440FX's turbo reset control register, as CF9h (PowerEdge 2100)
            cfg[0x93] &= ~0x04
            self._reset_control(value)
            return
        samurai = cfg is not None and cfg[0:4] == b"\x42\x10\x00\x30"
        if samurai and cfg is not None and reg == 0xCC:  # (its reset control register; POST
            cfg[0xCC] &= ~0x04  # sets bit 1, then bit 2, and waits in "jmp $")
            self._reset_control(value)
            return
        if samurai and cfg is not None and reg & 0xFC == 0x5C:
            # Micron's Samurai (0:18h.0): 5Ch-5Fh, a nibble per 32 KB from C0000 on: bit 0
            # writes the RAM, bit 1 reads it (an Intel PAM's the other way round), bits 2 and 3
            # pass the same to PCI; F0000-FFFFF as one here
            n = [b"\0\2\1\3"[cfg[0x5C + b // 2] >> 4 * (b % 2) & 3] for b in range(8)]
            pam = [n[7] << 4] + [bits * 0x11 for bits in n[:6]]
            self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))
            return
        if self.champion and cfg is not None and self.pci_addr == 0x80000090 and reg == 0x90:
            # a bit per DRAM bank, 8 here and 8 at 0:11h.0, which POST sizes one by one at
            # address 0, by where the RAM is seen again in the bank (81h: bank 0's end, 16 MB
            # units; 32 MB is the smallest it finds): the emulated memory is bank 0
            self._dram_row0(bool(cfg[0x90] & 1))
            end = cfg[0x81] << 24
            self.row_aliased = end if cfg[0x90] & 1 and end > self.ram_top else 0
            return
        if self.champion and cfg is not None and (self.pci_addr & 0x80FFFFFC) == 0x80000070:
            # 71h-73h: two bits per 16 KB from C0000 on, the lower one writes the RAM, the
            # upper one reads it (an Intel PAM's the other way round); 73h: per 32 KB
            swapped = [(b & 0x55) << 1 | (b & 0xAA) >> 1 for b in cfg[0x71:0x74]]
            pam = [swapped[2] & 0x30]
            for b in swapped[:2]:
                pam += [(b & 3) | (b & 0x0C) << 2, b >> 4 & 3 | (b & 0xC0) >> 2]
            pam += [(swapped[2] & 3) * 0x11, (swapped[2] >> 2 & 3) * 0x11]
            self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))
            return
        if self.serverworks and (self.pci_addr & 0x80FFFFFC) == 0x80000070 and port == 0xCFF:
            self._serverworks_shadow(value & 0xFF)
        if self.serverworks:  # (59h-5Fh are something else there: PowerEdge 2500 writes 58h)
            return
        if self.far_host and (self.pci_addr & 0x80FFFF00) == self.far_host and cfg is not None:
            if reg <= 0x5F and 0x58 < reg + size:
                # (bits 2-3 of a nibble: cacheable and, on the 82420EX, PCI: not of interest)
                far = bytes(b & 0x33 for b in cfg[0x59:0x60])
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), far))
            if reg <= 0x60 < reg + size and cfg[2:4] == b"\x86\x04":
                # the 82420EX's row 0 in MB, sized at address 0 with the others off as well
                self._dram_row0(cfg[0x60] != 0)
                top = cfg[0x60] << 20
                self.row_aliased = top if top > self.ram_top else 0
            return
        # PAM: only the host bridge (0:0.0)
        if self.far_host or (self.pci_addr & 0x80FFFF00) != 0x80000000:
            return
        host = self.pci_devices.get((0, 0))
        if self.ali_shadow is not None and host is self.ali_shadow:
            if reg <= 0x4D and 0x4A < reg + size:
                ali = self._ali_pam(self.ali_shadow)
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(ali)))
            return
        if self.supercore and host is not None:
            self._supercore_write(host, reg, size)
            return
        if self.aladdin and host is not None:
            if self.artx_vga is not None:  # M1561 (read off its BIOS's DRAM sizing and shadow
                # routines): DRAM row 0's end in 60h in units of 16 MB, Intel's PAM at 59h-5Fh
                if reg <= 0x60 < reg + size:
                    self._dram_row0(host[0x60] != 0)
                    self.row_aliased = host[0x60] << 24
                if reg <= 0x5F and 0x59 < reg + size:
                    intel = bytearray(host[0x59:0x60])
                    self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), intel))
                return
            if self.aladdin_pro:
                if reg <= 0x87 and 0x84 < reg + size:
                    pro = self._aladdin_pro_pam(host)
                    self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pro)))
                return
            base = self.aladdin_shadow
            if reg <= base + 3 and base < reg + size:
                aladdin = self._aladdin_pam(host, base)
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(aladdin)))
            if reg <= 0x61 and 0x60 < reg + size:
                # row 0's last MB (61h bits 3-0 and 60h: A31-A20; the M1531's and M1521's own
                # value is the MB after it, 0 with the row off); off where 61h bits 7-6 are
                # 00 on FPM/EDO DRAM (bits 5-4 00/01). The RAM is all in row 0, which AMI's
                # boot block sizes at address 0 with the other rows off, and whose size it
                # finds where the RAM is seen again (5aa-i-f7b)
                last = host[2:4] == b"\x41\x15"
                top = (((host[0x61] & 0x0F) << 8 | host[0x60]) + last) << 20
                on = bool(host[0x61] & 0xE0) and top > 0
                self._dram_row0(on)
                self.row_aliased = top if on and top > self.ram_top else 0
                self.alias_writes.clear()
                if self.row_aliased and self.row_hook is None:
                    self._want_hook("row_hook")
                elif not self.row_aliased and self.row_hook is not None:
                    self._park("row_hook")
            return
        if self.via_shadow:
            if reg <= 0x63 and 0x61 < reg + size and not self.pam_valid:
                # the first use of the shadow registers: from here on they decide; what
                # plain RAM holds now is the shadow RAM's contents
                self.shadow[:] = self.uc.mem_read(SHADOW_BASE, 0x40000)
                self.shadow_used = [True] * 16
                self.pam_valid, self.pci_used = True, True
            if reg <= 0x63 and 0x61 < reg + size and self.pam_valid:  # VIA shadow RAM
                # two bits per block (bit 1 read from RAM, bit 0 write to RAM): 61h C0000-
                # CFFFF and 62h D0000-DFFFF per 16 KB; 63h bits 7-6 E0000-EFFFF, 5-4 F0000-FFFFF
                def bits(v: int) -> int:  # as PAM bits: 0 read, 1 write
                    return (v >> 1 & 1) | (v & 1) << 1

                assert host is not None
                fields = [host[0x61 + b // 4] >> 2 * (b % 4) & 3 for b in range(8)]
                fields += [host[0x63] >> 6 & 3] * 4
                pam = [bits(host[0x63] >> 4 & 3) << 4] + [0] * 6
                for b, v in enumerate(fields):
                    pam[1 + b // 2] |= bits(v) << 4 * (b & 1)
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))
            return
        if host is not None and (self.sis_phoenix or host[0:4] in (SIS_5600, SIS_630)):
            if host[0:4] == SIS_5600 and reg <= 0x60 < reg + size:
                self.row_aliased = 256 << 20 if host[0x60] & 0x0F == 0x0B else 0
            if reg <= 0x73 and 0x70 < reg + size:  # a bit per 16 KB from C0000, bit 12
                # F0000-FFFFF: 70h-71h read from RAM, 72h-73h write to it (as POST uses them:
                # both set, copied, then the bit in 72h-73h cleared)
                reads, writes = struct.unpack("<HH", host[0x70:0x74])
                fields = [(reads >> b & 1) | (writes >> b & 1) << 1 for b in range(13)]
                pam = [fields[12] << 4] + [fields[b] | fields[b + 1] << 4 for b in range(0, 12, 2)]
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))
            return
        if host is not None and host[0:4] == SIS_501:
            if reg <= 0x56 and 0x52 < reg + size:
                shown = self._sis501_pam(host)
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(shown)))
            return
        if host is not None and host[0:4] in (SIS_5511, SIS_5597):
            base = 0x80 if host[0:4] == SIS_5511 else 0x70
            if reg <= base + 6 and base < reg + size and self.pam_valid:  # SiS 5597 (as 5571)
                # 70h-75h (5511: 80h-85h, 86h; as in 86Box's sis_5511_h2p.c):
                # C0000-EFFFF, one register per 32 KB; per 16 KB half a read bit
                # (80h lower, 08h upper: from RAM) and a write bit (20h, 02h: to RAM); 76h:
                # F0000-FFFFF, bit 7 read, bit 5 write. (POST sets A0h, copies, then 80h.)
                regs = host[base : base + 7]

                def sis_bits(byte: int) -> int:  # read (80h) and write (20h) as PAM bits 0 and 1
                    return (1 if byte & 0x80 else 0) | (2 if byte & 0x20 else 0)

                pam = [sis_bits(regs[6]) << 4] + [0] * 6
                for b in range(12):  # 16 KB blocks from C0000; odd ones use the low nibble
                    half = regs[b // 2] if b % 2 == 0 else regs[b // 2] << 4 & 0xFF
                    pam[1 + b // 2] |= sis_bits(half) << 4 * (b & 1)
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))
            return
        if host is not None and host[0:4] == b"\x86\x80\x30\x11":
            if reg <= 0x54 and 0x52 < reg + size:
                # the 815's sockets (a nibble each, 0 empty): two in 52h, the third in 54h. The
                # emulated memory is the first (W1641's boot block sizes each at address 0)
                others = host[0x52] >> 4 | host[0x54] & 0x0F
                self._dram_row0(not others or bool(host[0x52] & 0x0F))
        if host is not None and host[2:4] in (b"\x20\x71", b"\x22\x71", b"\x24\x71"):
            at_59 = value >> 8 * max(0x59 - reg, 0)  # (zeros do not count: the NetVista A21i's
            # boot block clears 58h-5Bh and uses 51h)
            if reg <= 0x5F and 0x59 < reg + size and at_59:  # PAM as on a 440BX: an 815 board
                self.pam_at_59 = True  # whose ROM names only its ICH (Phoenix "2962 Vent"), where
                # 51h means something else
            if reg <= 0x51 < reg + size and self.pam_valid and not self.pam_at_59:  # i810: one
                # register, 2 bits
                byte = value >> 8 * (0x51 - reg) & 0xFF  # (read, write RAM) per 64 KB from C0000
                fields = [byte >> 2 * k & 3 for k in range(4)]
                pam = [
                    fields[3] << 4,
                    fields[0] * 0x11,
                    fields[0] * 0x11,
                    fields[1] * 0x11,
                    fields[1] * 0x11,
                    fields[2] * 0x11,
                    fields[2] * 0x11,
                ]
                self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))
            if reg <= 0x52 < reg + size and not self.pam_at_59:
                # the DRAM rows (52h: a socket per nibble, 0 empty). The emulated memory is
                # the first socket's: while only the second is on, as PCChips's boot block
                # sizes it at address 0 too, nothing is there
                self._dram_row0(not host[0x52] or bool(host[0x52] & 0x0F))
            if not (reg <= 0x5F and 0x59 < reg + size):
                return
        host_id = int.from_bytes(bytes(host[2:4]), "little") if host else 0
        shift = ROW_SIZED_HOSTS.get(host_id)
        reserved = 0x88 if host_id in PAM_CACHE_HOSTS else 0xCC
        if shift and host is not None and reg <= 0x60 < reg + size:
            self._dram_row0(host[0x60] != 0)
            self.row_aliased = host[0x60] << shift if host[0x60] << shift > self.ram_top else 0
        for i in range(size):
            if self.pam_base <= reg + i <= self.pam_base + 6 and self.pam_valid:
                byte = value >> (8 * i) & 0xFF
                if byte & reserved and not self.logic_chip:  # not an Intel chipset, these
                    # mean else (686LCD-S, a 430HX, does set a reserved bit: 5Fh <- 0Fh)
                    self._pam_off()
                    return
                self._set_pam(reg + i - self.pam_base, byte)

    # command lengths (bytes with the command) of the 765/82077, by the low five bits
    FDC_LENGTHS = {
        0x03: 3,
        0x04: 2,
        0x05: 9,
        0x06: 9,
        0x07: 2,
        0x08: 1,
        0x09: 9,
        0x0A: 2,
        0x0C: 9,
        0x0D: 6,
        0x0E: 1,
        0x0F: 3,
        0x10: 1,
        0x11: 9,
        0x12: 2,
        0x13: 4,
        0x14: 1,
        0x16: 9,
        0x19: 9,
        0x1D: 9,
    }

    def _fdc_irq(self) -> None:
        self.fdc_pending = True
        self._fdc_check()

    def _fdc_check(self) -> None:
        """The interrupt hook (a call per instruction) only while IRQ 6 can get through: the
        controller's IRQ enabled (DOR bit 3) and IRQ 6 unmasked in the PIC."""
        if self.fdc_pending and self.fdc_dor & 0x08 and not self.pic_mask & 0x40:
            self._want_hook("irq0_hook")

    def _fdc_write(self, value: int) -> None:
        """A byte of a command; with the last one the command runs: no disk is in a drive,
        so reading and formatting end with "missing address mark"."""
        self.fdc_results = []
        self.fdc_cmd.append(value)
        code = self.fdc_cmd[0] & 0x1F
        if len(self.fdc_cmd) < self.FDC_LENGTHS.get(code, 1):
            return
        cmd, self.fdc_cmd = self.fdc_cmd, []
        drive = cmd[1] & 3 if len(cmd) > 1 else 0
        absent = drive >= self.fdc_drives
        if code == 0x04:  # sense drive status: ready, two sides, track 0
            self.fdc_results = [
                (
                    drive
                    if self.fdc_no_drive or absent
                    else 0x28 | (0x10 if not self.fdc_pcn[drive] else 0) | drive
                )
            ]
        elif code in (0x07, 0x0F):  # recalibrate / seek: done, IRQ 6
            self.fdc_pcn[drive] = cmd[2] if code == 0x0F else 0
            lost = 0x70 if absent and code == 0x07 else 0x20
            self.fdc_st0 = (0x48 if self.fdc_no_drive else lost) | drive
            # (the reset's "ready changed" results not yet sensed are gone: AMI's 1994 POST
            # senses one after the reset, then reads C1h for its recalibrate and beeps)
            self.fdc_reset_sense = 0
            self._fdc_irq()
        elif code == 0x08:  # sense interrupt status
            if self.fdc_reset_sense:  # after a reset: one per drive, "ready changed"
                self.fdc_results = [0xC0 | (4 - self.fdc_reset_sense), 0]
                self.fdc_reset_sense -= 1
            elif self.fdc_st0 is not None:
                self.fdc_results = [self.fdc_st0, self.fdc_pcn[self.fdc_st0 & 3]]
                self.fdc_st0 = None
            else:
                self.fdc_results = [0x80]  # nothing pending
        elif code == 0x10:  # version: an 82077
            self.fdc_results = [0x90]
        elif code == 0x0E:  # dump registers
            self.fdc_results = [0] * 10
        elif code == 0x14:  # lock
            self.fdc_results = [cmd[0] >> 3 & 0x10]
        elif code in (0x03, 0x12, 0x13):  # specify, perpendicular mode, configure
            pass
        elif code in self.FDC_LENGTHS:  # reading, writing, read ID, format: no disk
            c = self.fdc_pcn[drive]
            self.fdc_results = [0x40 | drive, 0x01, 0, c, 0, 1, 2]
            self._fdc_irq()
        else:
            self.fdc_results = [0x80]  # invalid command

    def _um8498_out(self, port: int, value: int) -> None:
        """UMC UM8498F (486 boards; Biostar MB-1433UIV, CH-498B; ports and shadow bits from
        MAME's um8498f.cpp, which calls them guesswork): A0h, 05h at 28h unlock, A5h locks,
        anything else selects a register at 2Ah. 35h is E0000-EFFFF, 36h F0000-FFFFF: bit 6
        reads and writes the shadow RAM, bit 4 only writes it. Without the registers POST's
        memory test overwrites the interrupt table and it beeps for ever."""
        if port == 0x2A:
            self.um8498_regs[self.um8498_index] = value
            if self.um8498_index in (0x35, 0x36):
                regs = self.um8498_regs

                def bits(reg: int) -> int:
                    return 3 if reg & 0x40 else 2 if reg & 0x10 else 0

                def shadow_on() -> None:
                    self.pam[0] = bits(regs[0x36]) << 4
                    self.pam[5] = self.pam[6] = bits(regs[0x35]) * 0x11
                    self.pci_used = True

                self._shadow_change(shadow_on)
        elif self.um8498_phase == 0:
            self.um8498_phase = 1 if value == 0xA0 else 0
        elif self.um8498_phase == 1:
            self.um8498_phase = 2 if value == 0x05 else 0
        elif value == 0xA5:
            self.um8498_phase = 0
        else:
            self.um8498_index = value

    def _scat_shadow(self) -> None:
        """C&T F82C235 (SCAT, 286 boards; register meaning from 86Box's scat.c): 4Ah-4Ch
        enable shadow RAM in 16 KB pieces from A0000 (C0000 is bit 8), only if the low
        nibble of 4Dh is at least 4; 49h write-protects C0000-FFFFF in 32 KB pieces. POST
        tests the whole of it over the ROM, which must come back afterwards."""
        regs = self.scat_regs
        enabled = regs[0x4A] | regs[0x4B] << 8 | regs[0x4C] << 16
        if regs[0x4D] & 0x0F < 4:
            enabled = 0
        blocks = []
        for b in range(16):
            on = enabled >> (b + 8) & 1
            blocks.append(on | (2 if on and not regs[0x49] >> (b // 2) & 1 else 0))
        pam = [(blocks[12] | blocks[14]) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= blocks[b] << 4 * (b & 1)

        def shadow_on() -> None:
            self.pam[0:7] = pam
            self.pci_used = True

        self._shadow_change(shadow_on)

    def _eisa_shadow(self, port: int, value: int) -> None:
        """An EISA system board's F000 shadow RAM and flash banks (Tulip, Phoenix 1.x of 1994,
        cat28f010, 128 KB with the BIOS in the lower half): 0C92h bits 0-1: 00 reads the ROM
        and writes the RAM behind it, 1x reads the RAM, 11 also writes it. POST copies itself
        to 1000:4400 and then into F000 that way, and loops at "jmp $" when F000 does not read
        back the copy. 0CA1h bit 3 shows the flash's other 64 KB in F000 (the image with its
        halves turned holds it at E0000): option ROMs from F000:8000, and the setup program,
        which F2 copies from F000:C000 into the shadow RAM. Both read back what was written
        (POST changes single bits with "in / and / or / out"). Its management controller
        sends 5 bits, its version, with a clock on EC00h bit 5 (F000:D952): that bit changes on
        every read (POST waited for it for ever)."""
        self.io_reads[port] = value
        if port == 0xCA1:
            if (value ^ (self.eisa_ca1 or 0)) & 8:
                if self.eisa_banks is None:
                    self.eisa_banks = (self.rom_view[0x30000:], self.rom_view[0x20000:0x30000])
                bank = self.eisa_banks[1 if value & 8 else 0]
                self._shadow_change(
                    lambda: setattr(self, "rom_view", self.rom_view[:0x30000] + bank)
                )
                self.rom_dirty.update(range(12, 16))
            self.eisa_ca1 = value
            return
        read = bool(value & 2)
        write = not read or bool(value & 1)
        bits = (1 if read else 0) | (2 if write else 0)
        self._shadow_change(lambda: self.pam.__setitem__(0, bits << 4))

    def _m6117_shadow(self) -> None:
        """The M6117's shadow RAM (DM&P M6117D datasheet): 14h C0000-DFFFF, 15h E0000-FFFFF,
        two bits per 32 KB from bit 0 (read from RAM, write to RAM). From its first use on
        these decide, as PAM bits; F0000-FFFFF, one PAM block, reads RAM when both halves do
        and takes writes when either does (a1320v15, w1380 and other M6117 boards: the POST
        module chain's head written into the F000 shadow was lost)."""
        bits = self.ali_regs[0x14] | self.ali_regs[0x15] << 8
        pam = [0] * 7
        for k in range(6):  # C0000-EFFFF: each 32 KB two 16 KB PAM blocks
            pair = bits >> 2 * k & 3
            pam[1 + k] = pair * 0x11
        f_read = bits >> 8 & 0x50 == 0x50
        f_write = bool(bits >> 8 & 0xA0)
        pam[0] = ((1 if f_read else 0) | (2 if f_write else 0)) << 4
        if not self.pam_valid or self.pam_base != 0x100:
            self.via_shadow, self.pam_valid, self.pam_base = False, True, 0x100
        self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), bytearray(pam)))
        if not self.pci_used:
            self._shadow_change(lambda: setattr(self, "pci_used", True))

    def _key_shadow(self) -> None:
        """Shadow RAM of the chipset with KEY_1409: registers 08h-0Bh for C0000, D0000, E0000
        and F0000, bits 0-3 a 16 KB block each, bit 4 read from RAM, bit 5 write to RAM (how
        POST uses them: 20h, the ROM copied onto itself, then 10h)."""
        assert self.key_regs is not None
        pam = bytearray(7)
        for k in range(12):
            reg = self.key_regs[8 + k // 4]
            if reg >> k % 4 & 1:
                pam[1 + k // 2] |= (reg >> 4 & 3) << (k % 2 * 4)
        if self.key_regs[0x0B] & 0x0F:  # (POST switches its four blocks together)
            pam[0] = self.key_regs[0x0B] & 0x30
        if not self.pam_valid or self.pam_base != 0x100:
            self.via_shadow, self.pam_valid, self.pam_base = False, True, 0x100
        self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), pam))
        if not self.pci_used:
            self._shadow_change(lambda: setattr(self, "pci_used", True))

    def _stpc_shadow(self) -> None:
        """STPC Client shadow RAM, as POST uses it: 25h is C0000-CFFFF, 26h D0000-DFFFF and 27h
        E0000-EFFFF in four 16 KB pieces, 28h bits 0-1 F0000-FFFFF; bit 2i writes and 2i+1
        reads the RAM (55h to copy a segment there, then AAh)."""
        regs = self.ali_regs

        def bits(pair: int) -> int:  # (PAM order: bit 0 reads, bit 1 writes)
            return (pair >> 1 & 1) | (pair & 1) << 1

        pam = [bits(regs[0x28]) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= bits(regs[0x25 + b // 4] >> 2 * (b % 4)) << 4 * (b & 1)

        def shadow_on() -> None:
            self.pam[0:7] = pam
            self.pci_used = True

        self._shadow_change(shadow_on)

    def _ali_write(self, value: int) -> None:
        if self.key_regs is not None:
            if self.ali_index != 0xFF:
                self.key_regs[self.ali_index] = value
            if 8 <= self.ali_index <= 0x0B:
                self._key_shadow()
            return
        if self.scat:
            self.scat_regs[self.ali_index] = value
            if 0x49 <= self.ali_index <= 0x4D:
                self._scat_shadow()
            return
        if self.stpc:
            self.ali_regs[self.ali_index] = value
            if 0x25 <= self.ali_index <= 0x28:
                self._stpc_shadow()
            return
        if self.ali_index == 0x10 and value == 0xF8 and self.ali_alias_hook is None:
            self.ali_regs[0x10] = value  # (AMI's sizing probe: see _ali_low_alias)
            self._want_hook("ali_alias_hook")
        # (the M6117's own unlock, 13h <- C5h, is not modelled as the ALi model: with it, AMI
        # 0626 boards that work locked (IC08R15) end at the memory chain walk; only reads
        # back, m6117_unlocked)
        if self.ali_index == 0x13:
            self.m6117_unlocked = value == 0xC5
        if self.m6117_unlocked and self.ali_index in (0x14, 0x15):
            self.ali_regs[self.ali_index] = value
            self._m6117_shadow()
            return
        if self.ali_index == 0x03:
            self.ali_unlocked = value == 0xC5
            if value == 0x69 and self.ali:  # (key of a second register bank, 80h up, that the
                self.ali_m1429 = True  # M1489 does not have: AMIBIOS 10/10/94 of 05CK5429)
            if self.ali_unlocked and not self.ali:
                # from now on the ROM is read-only as on the board (POST probes the flash
                # chip with JEDEC commands at E5555h/E2AAAh/E0000h, which would otherwise
                # overwrite the module table there)
                self.ali = True
                self._shadow_change(lambda: setattr(self, "pci_used", True))
            return
        if not self.ali_unlocked:
            if 0x10 <= self.ali_index < 0x60 or self.ali_index >= 0x70:
                self.not_neat = True  # (other chipsets' registers: 5CDP's 40h-57h)
            self.ali_regs[self.ali_index] = value
            if 0x10 <= self.ali_index < 0x50:
                self.below50 = True  # (5CDP's chipset: 40h-57h, its 52h something else)
            if (
                self.ali_index == 0x52
                and not self.neat
                and not self.pci_devices
                and not self.below50
                and (self.sis471 or not self.pci_used)
                and self.ali_regs[0x50]
            ):
                self.sis471 = True
                self._sis471_shadow(value)
                return
            if (
                self.ali_index in (0x68, 0x69)
                and value
                and not self.neat
                and not self.not_neat
                and not self.pci_devices
                and not self.pci_used
            ):
                # Chips & Technologies NEAT (82C212, 286/386 boards, about 1989: registers
                # 60h-6Fh behind 22h/23h): 68h/69h switch on shadow RAM behind C0000-FFFFF.
                # Writes there go to that RAM, reads keep coming from the ROM (AMI clears the
                # RAM with the ROM in sight, then copies the ROM into it: ABC Compact 286)
                self.neat = True

                def neat_on() -> None:
                    self.pam[0:7] = [0x20] + [0x22] * 6
                    self.pci_used = True

                self._shadow_change(neat_on)
            return
        if self.ali_index == 0x17 and not self.ali_m1429:  # (there: other cache bits)
            self._ali_cache_test(self.ali_regs[0x17], value)
        self.ali_regs[self.ali_index] = value
        if self.ali_index in (0x13, 0x14):
            self._ali_shadow()

    def _ali_cache_test(self, old: int, new: int) -> None:
        """ALi M1489 register 17h bit 5, "force L2 cache hit": memory cycles then end in the
        cache's SRAM. AMI writes its test pattern from address 0 up that way; the RAM below
        still holds the interrupt vectors when the bit is cleared (Cardinal, AMIBIOS 0625)."""
        if new & ~old & 0x20:
            self.ali_under_cache = bytes(self.uc.mem_read(0, 0xA0000))
        elif old & ~new & 0x20 and self.ali_under_cache:
            self.mem_writes.append((0, self.ali_under_cache))
            self.ali_under_cache = b""
            self.uc.emu_stop()

    def _ali_low_alias(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """While AMI's sizing probe holds F8h in ALi register 10h the first 16 KB is seen
        again every 4 KB, so its 4 KB test does not read back as on flat RAM (which no entry
        of its table matches: POST beeps forever)."""
        if self.ali_regs[0x10] != 0xF8 or addr & 0xFFF > 0x1000 - size:
            return
        data = (value & ((1 << 8 * size) - 1)).to_bytes(size, "little")
        for block in range(4):  # (the hook runs before the write: the value is written)
            if (addr & 0xFFF) + 0x1000 * block != addr:
                uc.mem_write((addr & 0xFFF) + 0x1000 * block, data)

    def _sis471_shadow(self, value: int) -> None:
        """SiS 85C471 (486 boards, registers 50h-75h behind 22h/23h; AMIBIOS 07/25/94 of
        Abit AH4 and Asus AN4R307, BIOS ID "...-SIS471G"). Register 52h: bit 7 reads
        F0000-FFFFF from the shadow RAM, bit 6
        write-protects it, bits 0-5 shadow C0000-EFFFF in 32 KB pieces (that split a guess).
        AMI copies the ROM in with 3Fh, runs from it write-protected (FFh), opens it for the
        runtime BIOS (BFh); its setup clears bit 7 to copy the ROM to 1000h again, which only
        works if the runtime BIOS written to F000 did not replace the ROM."""
        write = 0 if value & 0x40 else 2
        pam = [((1 if value & 0x80 else 0) | write) << 4] + [0] * 6
        for area in range(6):
            if value >> area & 1:
                pam[1 + area] = 0x33  # (both 16 KB blocks: read and write the RAM)

        def shadow_on() -> None:
            self.pam[0:7] = pam
            self.pci_used = True

        self._shadow_change(shadow_on)

    def _ali_shadow(self) -> None:
        """ALi M1489 shadow RAM: 13h enables it per 16 KB from C0000, 14h bits 0-3 per 32 KB
        from E0000; 14h bit 4 reads enabled areas from RAM, bit 5 writes them (AMI sets bit 5
        while it copies a module into F0000, then clears it). The M1429 (386/486 without PCI):
        13h enables it per 32 KB from C0000, 14h bit 0 reads enabled areas from RAM, bit 1
        writes them."""
        regs = self.ali_regs
        if self.ali_m1429:
            bits = regs[0x14] & 3
            pam = [(bits if regs[0x13] & 0xC0 else 0) << 4]  # F0000-FFFFF: one setting here
            pam += [bits * 0x11 if regs[0x13] >> b & 1 else 0 for b in range(6)]
            self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), pam))
            return
        bits = (1 if regs[0x14] & 0x10 else 0) | (2 if regs[0x14] & 0x20 else 0)
        blocks = [bits if regs[0x13] >> b & 1 else 0 for b in range(8)]
        blocks += [bits if regs[0x14] >> (b // 2) & 1 else 0 for b in range(8)]
        pam = [(blocks[12] | blocks[14]) << 4] + [0] * 6  # F0000-FFFFF: one setting here
        for b in range(12):
            pam[1 + b // 2] |= blocks[b] << 4 * (b & 1)
        self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), pam))

    def _opti_shadow(self) -> None:
        """OPTi 82C546/547, 82C571/572 and 82C596/597 shadow RAM (TMC PCI58PL; the register
        meanings as in 86Box's opti5x7.c): 04h is C0000-CFFFF and 05h
        D0000-DFFFF in four 16 KB pieces, bit pair 2i reads and 2i+1 writes the RAM; 06h bits
        0-1 are E0000-EFFFF, bits 2-3 F0000-FFFFF. AMI's boot block opens F0000-FFFFF, copies
        the runtime BIOS there and jumps to the reset vector: without this it restarts."""
        regs = self.opti_regs
        blocks = [regs[0x04 + b // 4] >> 2 * (b % 4) & 3 for b in range(8)]
        blocks += [regs[0x06] & 3] * 4
        pam = [(regs[0x06] >> 2 & 3) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= blocks[b] << 4 * (b & 1)
        if regs[0x06] & 3 == 2:
            # E0000-EFFFF written to the RAM with the ROM in sight: Supermicro's boot block
            # (S0712) copies the ROM's halves crosswise that way, F0000 to E0000 and back
            self.pci_used = True
        self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), pam))

    def _vesuvius_shadow(self, regs: dict[int, int]) -> None:
        """PicoPower Vesuvius shadow RAM (PT86C521 data book): a bit per 16 KB from C0000, in
        200h for reads from the RAM, in 201h for writes to it. Bit 12 is F0000-FFFFF: AMI's
        boot block (Viper 809) sets only that, copies 64 KB there and starts them (the LS
        version of the data book has bits 13-15 for the upper three parts)."""
        reads, writes = regs.get(0x200, 0), regs.get(0x201, 0)
        pam = [((reads >> 12 & 1) | (writes >> 12 & 1) << 1) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= ((reads >> b & 1) | (writes >> b & 1) << 1) << 4 * (b & 1)

        def shadow_on() -> None:
            self.pam[0:7] = pam
            self.pci_used = True

        self._shadow_change(shadow_on)

    def _vesuvius_banks(self, regs: dict[int, int]) -> None:
        """Its DRAM banks, as AMI's boot block sizes them: bits 0-7 are where the bank starts
        (MB), bits 8-10 its size (1 MB << n), bit 11 enables it. The emulated memory is bank 0
        and seen again throughout a larger bank; the others are empty."""
        on = [regs.get(bank, 0) & 0x0800 for bank in VESUVIUS_BANKS]
        window = 1 << 20 + (regs.get(0x202, 0) >> 8 & 7)
        self.row_aliased = window if on[0] and window > self.ram_top else 0
        self._dram_row0(bool(on[0]) or not any(on))

    def _opti895_shadow(self) -> None:
        """OPTi 82C895 (QDI V4P895P3; registers from 86Box's opti895.c): 22h bit 7 set reads
        F0000-FFFFF from the ROM and writes the RAM, clear reads and writes the RAM. Per
        16 KB: 26h bits 0-3 C0000-CFFFF, 23h bits 0-3 D0000-DFFFF, bits 4-7 E0000-EFFFF read
        the RAM; writes unless 26h bit 5, 22h bit 4 or 22h bit 3 protects them. Unshadowed
        blocks write the RAM with 26h bit 6."""
        r22, r23, r26 = self.opti_regs[0x22], self.opti_regs[0x23], self.opti_regs[0x26]
        # (F0000-FFFFF stays writable with 22h bit 7 clear, though 86Box protects it: the
        # 82C802G's AMI WinBIOS of 07/25/94 calls with SS = F000h right after, and its return
        # address was lost)
        pam = [(2 if r22 & 0x80 else 3) << 4] + [0] * 6
        groups = (r26 & 0x0F, r26 & 0x20, r23 & 0x0F, r22 & 0x10, r23 >> 4, r22 & 0x08)
        for b in range(12):
            read, protect = groups[b // 4 * 2] >> b % 4 & 1, groups[b // 4 * 2 + 1]
            write = not protect and (read or r26 & 0x40)
            pam[1 + b // 2] |= (read | (2 if write else 0)) << 4 * (b & 1)

        def shadow_on() -> None:
            self.pam[0:7] = pam
            self.pci_used = True

        self._shadow_change(shadow_on)

    def _vl48x_shadow(self) -> None:
        """VLSI VL82C48x shadow RAM (as in 86Box's vl82c480.c): registers 0Fh to 12h are the
        64 KB from C0000, D0000, E0000 and F0000, two bits for each 16 KB, bit 0 writes and
        bit 1 reads the RAM. F0000 is one piece here."""

        def bits(pair: int) -> int:  # (PAM order: bit 0 reads, bit 1 writes)
            return (pair >> 1 & 1) | (pair & 1) << 1

        blocks = [bits(self.ec_regs[0x0F + b // 4] >> 2 * (b % 4)) for b in range(16)]
        pam = [(blocks[12] & blocks[13] & blocks[14] & blocks[15]) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= blocks[b] << 4 * (b & 1)

        def shadow_on() -> None:
            self.pam[0:7] = pam
            self.pci_used = True

        self._shadow_change(shadow_on)

    def _fc_register(self, port: int) -> tuple[int, int]:
        """The register behind a port at FC20h: FC2Eh is one of several, chosen with FC22h."""
        return port, (self.fc_regs or {}).get((0xFC22, 0), 0) if port == 0xFC2E else 0

    def _fc_shadow(self) -> None:
        """Shadow RAM of the chipset with registers at FC20h (IBM Aptiva 2144, unidentified; as
        its POST uses them): FC2Eh, with FC22h as its index 0 to 2, is the 64 KB from C0000,
        D0000 and E0000, two bits for each 16 KB, bit 0 reads and bit 1 writes the RAM; the
        same bits of FC2Fh are F0000."""
        regs = self.fc_regs or {}
        pam = [(regs.get((0xFC2F, 0), 0) & 3) << 4]
        for index in range(3):
            value = regs.get((0xFC2E, index), 0)
            pam += [value & 3 | value << 2 & 0x30, value >> 4 & 3 | value >> 2 & 0x30]

        def shadow_on() -> None:
            self.pam[0:7] = pam
            self.pci_used = True

        self._shadow_change(shadow_on)

    def _via_shadow(self) -> None:
        """VIA VT82C496G and VT82C570M shadow RAM (Teknor PCI-935; the registers as in Ralf
        Brown's port list): 30h is C0000-CFFFF and 31h
        D0000-DFFFF in four 16 KB pieces, bit pair 2i writes and 2i+1 reads the RAM; 32h bits
        6-7 are E0000-EFFFF, bits 4-5 F0000-FFFFF. AMI's boot block uses it as on OPTi."""
        regs = self.via_regs

        def bits(pair: int) -> int:  # (PAM order: bit 0 reads, bit 1 writes)
            return (pair >> 1 & 1) | (pair & 1) << 1

        blocks = [bits(regs[0x30 + b // 4] >> 2 * (b % 4)) for b in range(8)]
        blocks += [bits(regs[0x32] >> 6)] * 4
        pam = [bits(regs[0x32] >> 4) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= blocks[b] << 4 * (b & 1)
        self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), pam))

    def _sis496_shadow(self, segments: int, control: int) -> None:
        """SiS 85C496 shadow RAM (44h-45h): 44h enables it per 32 KB from C0000 (bit 7:
        F8000-FFFFF); 45h bit 1 reads enabled areas from RAM, bit 0 write-protects them (AMI
        sets 02h, copies, then 03h). Areas not enabled are ROM (writes go to the bus)."""
        bits = (1 if control & 2 else 0) | (0 if control & 1 else 2)
        blocks = [bits if segments >> (b // 2) & 1 else 0 for b in range(16)]
        # F0000-FFFFF has one setting here (PAM0 bits 4-5): shadowed if either half is
        pam = [(bits if segments & 0xC0 else 0) << 4] + [0] * 6
        for b in range(12):
            pam[1 + b // 2] |= blocks[b] << 4 * (b & 1)
        self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), pam))

    def _umc_shadow(self, segments: int, control: int) -> None:
        """UMC 8881 shadow RAM: 55h bit 7 reads F0000-FFFFF from RAM and enables the reads of
        the C0000-EFFFF parts selected in 54h (bit 0: E0000-EFFFF, bit 1: C0000-C7FFF, bits
        2-7: 16 KB each from C8000); 55h bit 6 write-protects the RAM, else writes reach it."""
        write = 0 if control & 0x40 else 2
        on = bool(control & 0x80)
        masks = [2, 2, 4, 8, 0x10, 0x20, 0x40, 0x80, 1, 1, 1, 1]
        pam = [(int(on) | write) << 4] + [0] * 6
        for b, mask in enumerate(masks):
            bits = (1 if on and segments & mask else 0) | write
            pam[1 + b // 2] |= bits << 4 * (b & 1)
        self._shadow_change(lambda: self.pam.__setitem__(slice(0, 7), pam))

    def _apply_pam_off(self) -> None:
        """Plain RAM: shadow contents that were hidden become visible, nothing is protected."""
        before, self.shadow_before, self.pam_off_pending = self.shadow_before, None, False
        for b in range(16):
            if self.shadow_used[b] and before is not None and not before[b]:
                self.uc.mem_write(
                    SHADOW_BASE + b * 0x4000, bytes(self.shadow[b * 0x4000 : (b + 1) * 0x4000])
                )
        _flush_tb(self.uc)
        self._protect()

    def _pam_off(self) -> None:
        """Back to plain RAM at C0000-FFFFF: what was written to shadow RAM stays."""
        self._shadow_change(lambda: None)
        assert self.shadow_before is not None
        for b in range(16):  # shadow RAM written but not shown becomes visible
            if self.shadow_used[b] and not self.shadow_before[b]:
                self.shadow_newer[b] = True
        self.pam_valid, self.pci_used = False, False
        self.pam_off_pending, self.pam_gone = True, self.keep_rom

    def _scamp_write(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """VLSI SCAMP, banks 0 and 1 taken for 8 MB each (mode 9) while they hold 2 MB: these
        leave address bit 12 out, so what is written is seen 4 KB on too."""
        if self.scamp_mode == 9 and self.ram_top == 0x400000:
            data = (value & (1 << 8 * size) - 1).to_bytes(size, "little")
            uc.mem_write(addr ^ 0x1000, data)

    def _mirrored_write(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """The other half of row_aliased (see _open_bus_read), for a POST that sets bits in the
        mirrors and looks at address 0 for them."""
        if self.row_aliased and addr + size <= self.row_aliased:
            data = (value & (1 << 8 * size) - 1).to_bytes(size, "little")
            uc.mem_write(addr % self.ram_top, data)

    def _open_bus_read(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        if self.vga_card_rom is not None:  # the VGA card's expansion ROM, where it is enabled
            bar = int.from_bytes(bytes(self.pci_devices[(2, 0)][0x30:0x34]), "little")
            base = bar & 0xFFFF0000
            if bar & 1 and base and base <= addr < base + len(self.vga_card_rom):
                uc.mem_write(addr, self.vga_card_rom[addr - base : addr - base + size])
                return
        if self.sis496 and 2 * self.ram_top <= addr <= 3 * self.ram_top - size:
            # the RAM seen again at twice its size: how AMI's sizing on the SiS 85C496 finds
            # a 16 MB bank (the pattern from address 0 at +32 MB, not at +16 MB)
            uc.mem_write(addr, bytes(uc.mem_read(addr - 2 * self.ram_top, size)))
            return
        if self.alias_writes and self.row_aliased and addr + size <= self.row_aliased:
            ram = uc.mem_read(addr % self.ram_top, size)
            for i in range(size):
                ram[i] = self.alias_writes.get(addr % self.ram_top + i, ram[i])
            uc.mem_write(addr, bytes(ram))
            return
        if self.row_aliased and addr + size <= self.row_aliased:
            # within DRAM row 0 (430FX/HX/VX/TX) the RAM is seen again every ram_top bytes, as
            # DIMMs with fewer address lines than the row is set for are: AMI finds its size so
            uc.mem_write(addr, bytes(uc.mem_read(addr % self.ram_top, size)))
            return
        if addr in self.kept_space:
            return
        if 0xFFB00000 <= addr < 0xFFC00000 and addr & 0xFFFF == 2:
            # a firmware hub's block lock registers (Intel 82802, at +2 in each 64 KB block
            # of its register space) keep what is written: AMI Hi-Flex on the 810 (MSI
            # MS-6305) writes 0 to each and waits until it reads back 0
            return
        if addr == 0xFFBC0100:
            # its general purpose inputs (82802 at FFBC0100h, 5 pins), pulled up, no jumper set:
            # nr120102's boot block takes FGPI4 low for the recovery jumper
            uc.mem_write(addr, b"\x1f")
            return
        if 0xFEE00000 <= addr < 0xFEE01000:
            # the local APIC's registers keep what is written (0 at first): the interrupt
            # command register's delivery status reads idle, as multiprocessor setup waits for
            return
        if 0xFED00000 <= addr < 0xFEE00000 and bytes(self.pci_devices.get((17, 0), b"")[0:4]) in (
            b"\x06\x11\x09\x84",
            b"\x06\x11\x24\x83",
        ):
            # VX855/CX700 chipset registers there (an SPI controller like an ICH's: Wyse Cx0's
            # TrustedCore waits for its cycle-in-progress bit to clear): idle, all 0
            uc.mem_write(addr, bytes(size))
            return
        if addr >= 0xFE000000:  # (chipset space: keeps what is written; Tyan's Phoenix 4.0
            return  # puts its protected-mode stack at FEF2xxxxh)
        if addr >= 0xF8000000:  # (also kept: the OptiPlex 780 boot block keeps status
            return  # words and a descriptor table at F8xxxxxxh)
        uc.mem_write(addr, b"\xff" * size)  # whatever was written there is gone

    def _alias_write(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """A write above the RAM but within DRAM row 0, where the RAM is seen again: kept beside
        it for reads up there (writing the RAM itself from this hook is not safe)."""
        if self.row_aliased and addr + size <= self.row_aliased:
            for i in range(size):
                self.alias_writes[(addr + i) % self.ram_top] = value >> 8 * i & 0xFF

    def _row_write(
        self, uc: Uc, access: int, addr: int, size: int, value: int, generation: int
    ) -> None:
        """A write to the RAM itself (its start, where the sizing tests): newer than what was
        written through the addresses above."""
        if self.alias_writes and generation == self.hook_generation["row_hook"]:
            for i in range(size):
                self.alias_writes.pop(addr + i, None)

    def _apic_smi(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """An SMI sent through the local APIC (ICR delivery mode 010b): the code waiting for
        its handler has just been unpacked; it is patched (SMI_FLAG_WAIT) and run anew.
        Dell's wait (DELL_SMI_WAIT) is in the code running now: it is patched between two
        runs."""
        if addr == 0xFEE00300 and value >> 8 & 7 in (5, 6):
            # INIT or start-up to another processor (bits 18-19 = 3: to all others): none
            # accepts it, which a P6 notes in its error status register (Dell Workstation
            # 610 waits for that)
            others = value >> 18 & 3
            if others == 3 or others == 0 and uc.mem_read(0xFEE00313, 1)[0] & 0x0F:
                uc.mem_write(0xFEE00280, b"\x04")
            return
        if addr != 0xFEE00300 or value >> 8 & 7 != 2:
            return
        code = bytes(uc.mem_read(self._code_address(), 24))
        acer_waits = any(wait in code for wait in ACER_SMI_WAITS)
        if self.smm or acer_waits or code.startswith(PHOENIX_SMI_WAIT):
            if not value >> 18 & 3 and int.from_bytes(uc.mem_read(0xFEE00310, 4), "little") >> 24:
                return  # (to a second processor, which is not there)
            self.smm = True
            self._smi()
            return
        # (the wait comes after the SMI; dell_nvram: a Dell without the mark, GX240)
        dell = self.dell_server or self.dell_nvram or DELL_MARK in self.acc_rom
        if not (self.smi_flag_wait or dell):
            return
        if DELL_SMI_WAIT.search(bytes(uc.mem_read(0, 0x100000))):
            self.smi_ack_pending = self.flush_pending = True
            uc.emu_stop()
        elif self.smi_flag_wait and self._patch_msr_reads():
            self.flush_pending = True  # (once: the store is done again when the run goes on)
            uc.emu_stop()

    def _smi(self) -> None:
        """An SMI: taken between two runs. (The instruction that raised it is run again after
        them; it must not raise a second one.)"""
        at = self._code_address()
        if at == self.smi_from:
            self.smi_from = -1
            return
        self.smi_from, self.smi_pending = at, True
        self.uc.emu_stop()

    def _software_smi(self, port: int, value: int) -> None:
        """An SMI through the chipset's command port, noted in its status register (which the
        handler looks at and clears)."""
        self.apm_command = value
        by_number = bytes(self.uc.mem_read(self._code_address(), 1)) == b"\xe6"
        self.smi_io = port << 16 | (0x80 if by_number else 0) | 1 << 1 | 1
        if port != 0xB2:  # a VT82C686: global status, bit 6 (at once 0 when the handler clears it)
            self.pm_regs[0x2F] = value
            self.pm_regs[0x28] |= 0x40
        elif self._piix4_pm():
            self.pm_regs[0x18] |= 0x20  # GLBSTS, APM_STS
        elif self.ich_smi_status:
            self.pm_regs[0x34] |= 0x20  # SMI_STS, APM_STS
            if self.smm_outside is not None:  # (Dell's handler writes 0 there, then clears it)
                return
        self._smi()

    def _guard_tseg(self, closed: bool) -> None:
        """The top of the RAM as the SMM handler's own (TSEG; the 945G's ESMRAMC, 0:0.0 9Eh):
        outside SMM writes do not reach it. (POST clears all of the RAM.)"""
        if self.tseg_guarded is None or self.smbase < 0x100000:
            return
        if self.smbase not in self.tseg_guarded:  # (DXP061 moves its handler there later)
            size = 1 << 20
            if self.tseg_guarded:
                self.uc.mem_protect(self.tseg_guarded[0], size, UC_PROT_ALL)
            self.tseg_guarded = range(self.smbase, self.smbase + size)
            hook = UC_HOOK_MEM_WRITE_PROT
            self.uc.hook_add(hook, lambda *_: True, None, self.smbase, self.smbase + size - 1)
        area = self.tseg_guarded
        self.uc.mem_protect(area[0], len(area), UC_PROT_READ if closed else UC_PROT_ALL)

    def _smm_switch(self) -> None:
        """Into SMM after an SMI: the state saved at SMBASE + FE00h and up, then real mode at
        SMBASE + 8000h with the SMRAM in view. After RSM back again, with the registers and the
        SMBASE the handler left in that area. (Unicorn's own copy of the state keeps what the
        area has no documented place for, as the segments' bases.)"""
        uc = self.uc
        self._guard_tseg(self.smm_outside is not None)
        if self.smm_outside is None:
            self.smi_pending = False
            if self._code_address() != self.smi_from:
                self.smi_from = -1
            values = {reg: uc.reg_read(reg) & 0xFFFFFFFF for reg in SMM_SAVED}
            self.smm_outside = uc.context_save(), values, self.cs_alias
            self.cs_alias = False
            if not self.smram_open:
                self._swap_smram()
            area = self.smbase + 0x8000
            for reg, offset in SMM_SAVED.items():
                uc.mem_write(area + offset, struct.pack("<I", values[reg]))
            # (Fujitsu Siemens D1875's handler knows a Pentium 4's revisions only)
            pentium_4 = self.cpu_p4_signature and not self.cpu_amd or self.sis_phoenix
            uc.mem_write(area + SMM_REVISION, struct.pack("<I", 0x30004 if pentium_4 else 0x20000))
            if pentium_4:
                uc.mem_write(area + SMM_IO_STATE, struct.pack("<I", self.smi_io))
            self.smi_io = 0
            uc.mem_write(area + SMM_BASE, struct.pack("<I", self.smbase))
            uc.reg_write(UC_X86_REG_CR0, values[UC_X86_REG_CR0] & ~0x8000000D)
            uc.reg_write(UC_X86_REG_EFLAGS, 2)
            for reg in (UC_X86_REG_DS, UC_X86_REG_ES, UC_X86_REG_SS):
                uc.reg_write(reg, 0)
            uc.reg_write(x86_const.UC_X86_REG_FS, 0)
            uc.reg_write(x86_const.UC_X86_REG_GS, 0)
            if self.smbase < 0x100000:
                uc.reg_write(UC_X86_REG_CS, self.smbase >> 4)
            else:  # (at the end of the RAM: the segment's base is the SMBASE, not CS * 16)
                self._reset_alias(self.smbase)
            uc.reg_write(UC_X86_REG_EIP, 0x8000)
        else:
            self.rsm_pending = False
            (outside, values, self.cs_alias), self.smm_outside = self.smm_outside, None
            area = self.smbase + 0x8000
            read = {
                r: int.from_bytes(uc.mem_read(area + o, 4), "little") for r, o in SMM_SAVED.items()
            }
            self.smbase = int.from_bytes(uc.mem_read(area + SMM_BASE, 4), "little")
            if not self.smram_open:
                self._swap_smram()
            uc.context_restore(outside)
            for reg, value in read.items():
                if value != values[reg]:
                    uc.reg_write(reg, value)
        self._hook_planes()
        _flush_tb(uc)

    def _finish_clear(self, at: int) -> None:
        """The rest of a "rep stosd" that clears RAM above 1 MB, done at once: Unicorn runs it
        dword by dword (half a minute for 64 MB). Protected mode only: the segment's base is
        that of its descriptor."""
        uc = self.uc
        if uc.mem_read(at, len(CLEAR_RAM)) != CLEAR_RAM or not uc.reg_read(UC_X86_REG_CR0) & 1:
            return
        _, table, limit, _ = uc.reg_read(UC_X86_REG_GDTR)
        selector = uc.reg_read(UC_X86_REG_ES) & 0xFFFC
        if not 0 < selector < limit or uc.reg_read(UC_X86_REG_EFLAGS) & 0x400:
            return
        entry = uc.mem_read(table + selector, 8)
        edi, ecx = uc.reg_read(UC_X86_REG_EDI), uc.reg_read(UC_X86_REG_ECX)
        start = int.from_bytes(entry[2:5] + entry[7:8], "little") + edi
        count = min(ecx, (self.ram_top - start) // 4)
        if start < 0x110000 or count <= 0:
            return
        uc.mem_write(start, struct.pack("<I", uc.reg_read(UC_X86_REG_EAX)) * count)
        uc.reg_write(UC_X86_REG_EDI, edi + 4 * count)
        uc.reg_write(UC_X86_REG_ECX, ecx - count)

    def _swap_smram(self) -> None:
        """The other side of A0000-BFFFF comes into view: the SMRAM or the video memory."""
        size = self.smram_size
        view = bytes(self.uc.mem_read(0xA0000, size))
        self.uc.mem_write(0xA0000, self.smram_hidden[:size])
        self.smram_hidden = view + self.smram_hidden[size:]

    def _hook_planes(self) -> None:
        """The read hook of the graphics planes, not there in SMM: Unicorn loses the IP of a
        RETF (real mode) that reads its CS under a read hook, and a PowerEdge 860's handler
        has its stack at A000:FC00 and calls the BIOS in F000."""
        if self.smm_outside is None and self.vga_read_hook is None:
            self.vga_read_hook = self.uc.hook_add(
                UC_HOOK_MEM_READ, self._vga_read, None, 0xA0000, 0xAFFFF
            )
        elif self.smm_outside is not None and self.vga_read_hook is not None:
            self.uc.hook_del(self.vga_read_hook)
            self.vga_read_hook = None

    def _smram_in_view(self) -> bool:
        """The SMRAM is seen at A0000 now (open, or in SMM), not the video memory: a handler
        copied there in a graphics mode does not go into its planes (ec41e0)."""
        return self.smm_outside is not None or self.smram_open != self.smram_pending

    def _sis496_bank_read(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """SiS 85C496 DRAM banks (ends in 48h-4Fh): the RAM is all in bank 0; while its end
        is 0, the bank being sized at address 0 is one of the empty ones."""
        if self.pci_devices[(5, 0)][0x48] == 0:
            uc.mem_write(addr, b"\xff" * size)

    def _sis5600_bank_read(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """SiS 5600 DRAM banks (60h-62h their types, bits 7-6 the kind of DRAM, 11 SDRAM; 63h
        bits 0-2 which are there): the RAM is the SDRAM DIMM in bank 0. AMI sizes one bank after
        the other at address 0, set up as type 0Bh (13 rows, 10 columns, 4 internal banks), and
        tells the DIMM by the address lines that this one does not use: the RAM is seen again
        there."""
        host = self.pci_devices[(0, 0)]
        if not host[0x63] & 0x01 or host[0x60] & 0xC0 != 0xC0:
            uc.mem_write(addr, b"\xff" * size)
        elif addr >= 0x1000 and host[0x60] & 0x0F == 0x0B:
            uc.mem_write(addr, bytes(uc.mem_read(addr & 0xF, size)))

    def sis_dimm(self) -> None:
        """The DRAM banks of a SiS 530 (given as a 5597, whose shadow registers it has) or 630: the
        RAM is the SDRAM DIMM in bank 0, for a POST that sizes the banks one after the other."""
        self.uc.hook_add(UC_HOOK_MEM_READ, self._sis_bank_read, None, 0, 7)
        for line in SIS_UNUSED_LINES[0x0F if self.sis630 else 0x0B]:
            at = 1 << line
            self.uc.hook_add(UC_HOOK_MEM_WRITE, self._sis_bank_write, None, at, at + 7)
        if self.sis630:
            self.uc.hook_add(UC_HOOK_MEM_READ, self._sis630_side_read, None, 0x2000, 0x2007)

    def _sis_bank_read(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """Nothing at address 0 while 63h (bits 0-2: the banks that are there) has bank 0 off."""
        if self.pci_devices[(0, 0)][0x63] & 0x07 in (2, 4, 6):
            uc.mem_write(addr, b"\xff" * size)

    def _sis630_side_read(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """With bank 0 set up as double-sided (60h bit 5) A13 selects the side: the DIMM has one."""
        host = self.pci_devices[(0, 0)]
        if host[0x63] & 0x01 and host[0x60] & 0x2F == 0x24:
            uc.mem_write(addr, b"\xff" * size)

    def _sis_bank_write(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """With bank 0 set up as the largest type (60h bits 3-0), what is written at an address
        line the DIMM does not use lands at address 0: Acer's POST looks the DIMM's type up by
        these lines."""
        host = self.pci_devices[(0, 0)]
        if host[0x63] & 0x01 and host[0x60] & 0x0F == (0x0F if self.sis630 else 0x0B):
            data = (value & (1 << 8 * size) - 1).to_bytes(size, "little")
            uc.mem_write(addr & 7, data)

    def _clear_screen(self, attr: int) -> None:
        self.uc.mem_write(VRAM, bytes([0x20, attr]) * (COLS * ROWS))

    def _page_start(self) -> int:
        return VRAM + self.page * PAGE_SIZE

    def _cursor(self) -> tuple[int, int]:
        col, row = self.uc.mem_read(0x450 + 2 * self.page, 2)
        return col, row

    def _set_cursor(self, col: int, row: int) -> None:
        self.uc.mem_write(0x450 + 2 * self.page, bytes([col & 0xFF, row & 0xFF]))

    def _put(self, col: int, row: int, ch: int, attr: int | None) -> None:
        if 0 <= col < COLS and 0 <= row < ROWS:
            addr = self._page_start() + (row * COLS + col) * 2
            self.uc.mem_write(addr, bytes([ch]) if attr is None else bytes([ch, attr]))

    def _scroll(
        self, lines: int, attr: int, top: int, left: int, bottom: int, right: int, up: bool
    ) -> None:
        start = self._page_start()
        bottom, right = min(bottom, ROWS - 1), min(right, COLS - 1)
        height = bottom - top + 1
        rows = [
            [self.uc.mem_read(start + (r * COLS + left) * 2, (right - left + 1) * 2)]
            for r in range(top, bottom + 1)
        ]
        blank = bytes([0x20, attr]) * (right - left + 1)
        for i in range(height):
            src = i + lines if up else i - lines
            data = rows[src][0] if lines and 0 <= src < height else blank
            if lines == 0:
                data = blank
            self.uc.mem_write(start + ((top + i) * COLS + left) * 2, bytes(data))

    def _teletype(self, ch: int, attr: int | None) -> None:
        col, row = self._cursor()
        if ch == 0x0D:
            col = 0
        elif ch == 0x0A:
            row += 1
        elif ch == 0x08:
            col = max(0, col - 1)
        elif ch == 0x07:
            pass
        else:
            self._put(col, row, ch, attr)
            col += 1
            if col >= COLS:
                col, row = 0, row + 1
        if row >= ROWS:
            self._scroll(1, 0x07, 0, 0, ROWS - 1, COLS - 1, True)
            row = ROWS - 1
        self._set_cursor(col, row)

    # --- interrupts -------------------------------------------------------------------------

    def _set_cf(self, value: bool) -> None:
        flags = self.uc.reg_read(UC_X86_REG_EFLAGS)
        self.uc.reg_write(UC_X86_REG_EFLAGS, flags | 1 if value else flags & ~1)

    def _set_zf(self, value: bool) -> None:
        flags = self.uc.reg_read(UC_X86_REG_EFLAGS)
        self.uc.reg_write(UC_X86_REG_EFLAGS, flags | 0x40 if value else flags & ~0x40)

    def press_keys(
        self,
        scancodes: list[int],
        when_text: str = "",
        paced: bool = False,
        when_code: int | None = None,
    ) -> None:
        """Keys pressed on the keyboard itself (scan codes), e.g. DEL during POST: each one is
        put in the 8042 and raised as IRQ 1 once the program has an INT 09h handler and
        interrupts enabled, and has read the previous one. With when_text, typing starts
        only when that text is on the screen (like a person waiting for "Hit DEL ..."), with
        when_code when POST has written that code to port 80h (a logo hides the text).
        paced: each key (prefix, make and break code) is pressed only when the program asks
        for input with nothing in its buffer, as a person reacts to the screen; programs
        that clear the buffer after a key do not lose the next one."""
        # a reply to a keyboard command nobody read (e.g. FA AB 83 for "read ID") would sit
        # in front of the keys for good: a real keyboard's bytes would long have been taken
        if self.kbc_queue and self.kbc_queue[0] in KBC_REPLIES:
            self.kbc_queue, self.irq_pending = [], False
        # releases still to come from the previous keys go first
        self.hw_keys = [b for b in self.hw_keys if b >= 0x80 or b in (0xE0, 0xE1)] + list(scancodes)
        self.hw_keys_when, self.hw_keys_code = when_text.encode(), when_code
        self.hw_paced, self.key_wanted, self.hw_prev = paced, False, 0
        # (the looks before the run stopped do not count: AMIBIOS 7 may have a redraw of the
        # clock queued, which would land on the next page if the key came at the first look)
        self.idle_looks = 0
        self.bios_keyboard = True
        self._start_typing()

    def _start_typing(self) -> None:
        if self.irq_hook is not None or not self.hw_keys:
            return
        if self.hw_keys_code is not None and self.hw_keys_code not in self.post_codes_seen:
            return
        if self.hw_keys_when:
            text = bytes(self.uc.mem_read(self._page_start(), COLS * ROWS * 2))[0::2]
            if self.hw_keys_when not in text:
                return
        self._want_hook("irq_hook")

    def _irq1_again(self) -> None:
        """The keyboard hook back after it was parked while IRQ 1 was held back."""
        if (
            self.irq1_parked
            and self.irq_hook is None
            and self.irq_pending
            and (self.kbc_command_byte & 0x01 and not self.pic_mask & 0x02)
        ):
            self.irq1_parked = False
            self._want_hook("irq_hook")

    def _irq1(self, uc: Uc, address: int, size: int, generation: int) -> None:
        if generation != self.hook_generation["irq_hook"] or self.irq_hook is None:
            return
        # the next key goes into the 8042 output buffer as soon as it is empty and the keyboard
        # is enabled; programs may read it there directly (POST polls port 60h for DEL)
        if not self.kbc_queue:
            self.irq_pending = False
            if self.key_gap > 0:  # the INT 09h handler finishes before the next byte comes
                self.key_gap -= 1
                return
            if not self.hw_keys and not self.kbd_tested:
                self._retire("irq_hook")
                return
            if self.kbc_command_byte & 0x10:  # keyboard disabled
                return
            if self.kbd_tested:  # (see _kbc_command, ADh)
                self.kbc_queue, self.irq_pending, self.kbc_aux = [0xAA], True, False
                self.kbd_tested = False
                return
            byte = self.hw_keys[0]
            # pressing and releasing are separate moments (a prefix belongs to its code):
            # programs that act on a key and then wait for its release see both in order
            starts_key = byte in (0xE0, 0xE1) or self.hw_prev not in (0xE0, 0xE1)
            if self.hw_paced and starts_key:
                if not self.key_wanted:
                    # a long wait (e.g. while a setup draws its screen) without a call per
                    # block: INT 16h brings the hook back. Short waits keep it, since adding a
                    # hook makes Unicorn translate the code again.
                    self.key_idle += 1
                    if self.key_idle > 50_000:
                        self._park("irq_hook")
                    return
                self.key_idle = 0
                code = self.hw_keys[1] if byte in (0xE0, 0xE1) and len(self.hw_keys) > 1 else byte
                # a press uses up the program's request; a release does too when the program
                # polls (AH=01h/11h), so the next press waits for another look at the keyboard,
                # but not when it waits inside INT 16h (AH=00h/10h): it gets the next key there
                if code < 0x80 or not self.key_wait_blocking:
                    self.key_wanted, self.idle_looks = False, 0
                if code < 0x80:
                    self._advance_ticks(9)  # about half a second passes between two keys
            if byte < 0x80:
                self._note_post_screen()
            self.hw_prev = self.hw_keys.pop(0)
            self.kbc_queue, self.irq_pending, self.kbc_aux = [self.hw_prev], True, False
        elif self.reply_grace > 0 and not self.irq_pending:
            # the program that sent the command polls for its reply at once: it reads it
            # before IRQ 1's handler can take it (ICT 54IT6, AMI WinBIOS 07/15/95: C0h,
            # then a wait for the byte without a timeout while DEL is typed)
            self.reply_grace -= 1
        elif not self.irq_pending and not self.kbc_aux and self.kbc_reads != self.irq_read_mark:
            # a byte left in the output buffer (e.g. an unread command reply) raises IRQ 1 too,
            # once: the INT 09h handler reads it, and the keys behind it can follow
            self.irq_pending, self.irq_read_mark = True, self.kbc_reads
        # IRQ 1 follows only with the interrupt enabled in the 8042 command byte, IRQ 1
        # unmasked in the PIC and interrupts enabled in the CPU
        # (and not while its handler runs: the PIC holds IRQ 1 in service until the EOI,
        # though handlers may enable interrupts before they read the byte)
        if not self.irq_pending or not uc.reg_read(UC_X86_REG_EFLAGS) & 0x200:
            return
        ip = (address - (uc.reg_read(UC_X86_REG_CS) << 4)) & 0xFFFFFFFF
        if (
            not self.kbc_command_byte & 0x01
            or self.pic_mask & 0x02
            or self.irq1_in_service
            or ip > 0xFFFF
        ):  # held back by the 8042, the PIC or protected mode
            # for long (a memory test with IRQ 1 masked): without a call per instruction; a
            # write to the PIC mask, an EOI or a new 8042 command byte brings the hook back
            self.irq1_blocked += 1
            if self.irq1_blocked > 50_000:
                self.irq1_blocked, self.irq1_parked = 0, True
                self._park("irq_hook")
            return
        uc.reg_write(UC_X86_REG_EIP, ip)  # the interrupt returns to the start of this block
        if self._deliver(uc, 9):
            self.irq_pending, self.irq1_in_service, self.irq1_blocked = False, True, 0
        else:  # no INT 09h handler yet (DEL tapped early in POST): wait for one without a
            # call per instruction; the PIC set-up or an EOI brings the hook back
            self.irq1_blocked += 1
            if self.irq1_blocked > 50_000:
                self.irq1_blocked, self.irq1_parked = 0, True
                self._park("irq_hook")

    def _aux_irq(self, uc: Uc, address: int, size: int, generation: int) -> None:
        """IRQ 12 (INT 74h) for a byte from the PS/2 mouse waiting in the 8042, once per byte,
        with the mouse interrupt on in the command byte (bit 1), IRQ 12 and the cascade
        unmasked and interrupts enabled: Apricot HN440's PhoenixBIOS sends D4h commands and
        waits until its INT 74h handler has read the reply."""
        if generation != self.hook_generation["aux_hook"] or self.aux_hook is None:
            return
        if not self.kbc_queue or not self.kbc_aux:
            self._retire("aux_hook")
            return
        if (
            self.aux_mark == self.kbc_reads
            or not self.kbc_command_byte & 0x02
            or self.pic2_mask & 0x10
            or self.pic_mask & 0x04
            or not uc.reg_read(UC_X86_REG_EFLAGS) & 0x200
        ):
            return
        ip = (address - (uc.reg_read(UC_X86_REG_CS) << 4)) & 0xFFFFFFFF
        if ip > 0xFFFF:
            return
        uc.reg_write(UC_X86_REG_EIP, ip)  # (the interrupt returns to the start of this block)
        if self._deliver(uc, 0x74):
            self.aux_mark = self.kbc_reads

    def _deliver(self, uc: Uc, intno: int) -> bool:
        """Run the handler the ROM installed itself (POST sets up INT 13h/15h etc.) like the
        CPU would: push FLAGS, CS, IP and jump through the vector. False when there is none."""
        off, seg = struct.unpack("<HH", uc.mem_read(intno * 4, 4))
        if (off, seg) == (0x500, 0) or uc.reg_read(UC_X86_REG_CR0) & 1:
            return False
        r = uc.reg_read
        flags = r(UC_X86_REG_EFLAGS)
        # push FLAGS / push CS / push IP / jmp far handler
        stub = struct.pack(
            "<BHBHBHBHH",
            0x68,
            flags & 0xFFFF,
            0x68,
            r(UC_X86_REG_CS),
            0x68,
            r(UC_X86_REG_IP),
            0xEA,
            off,
            seg,
        )
        uc.mem_write(DELIVER_STUB_AT, stub)
        uc.ctl_remove_cache(DELIVER_STUB_AT, DELIVER_STUB_AT + 16)
        uc.reg_write(UC_X86_REG_EFLAGS, flags & ~0x300)  # clear IF and TF
        uc.reg_write(UC_X86_REG_CS, 0)
        uc.reg_write(UC_X86_REG_EIP, DELIVER_STUB_AT)
        return True

    def _deliver_pm(self, uc: Uc, intno: int) -> bool:
        """A CPU exception in protected mode through the program's own IDT gate, as the CPU
        would (Unicorn hands every interrupt to the hook instead): FLAGS, CS, IP and, for
        the exceptions that have one, an error code (0) pushed, CS:EIP from the gate. The
        early Award 286 BIOS tests its exception handlers with BOUND (INT 5): ignored, the
        faulting instruction ran again for good. False when there is no usable gate."""
        r = uc.reg_read
        _, idt_base, idt_limit, _ = r(UC_X86_REG_IDTR)
        if intno * 8 + 7 > idt_limit:
            return False
        gate = bytes(uc.mem_read(idt_base + intno * 8, 8))
        kind = gate[5] & 0x9F  # present, type (DPL ignored: the BIOS runs in ring 0)
        if kind not in (0x86, 0x87, 0x8E, 0x8F):  # 286 / 386 interrupt and trap gates
            return False
        wide = kind >= 0x8E
        target = gate[0] | gate[1] << 8 | ((gate[6] | gate[7] << 8) << 16 if wide else 0)
        selector = gate[2] | gate[3] << 8
        _, gdt_base, gdt_limit, _ = r(UC_X86_REG_GDTR)
        ss = r(UC_X86_REG_SS)
        if ss & 4 or (ss & ~7) + 7 > gdt_limit or (selector & ~7) + 7 > gdt_limit:
            return False
        d = bytes(uc.mem_read(gdt_base + (ss & ~7), 8))
        ss_base, big_stack = d[2] | d[3] << 8 | d[4] << 16 | d[7] << 24, bool(d[6] & 0x40)
        flags, cs, eip = r(UC_X86_REG_EFLAGS), r(UC_X86_REG_CS), r(UC_X86_REG_EIP)
        words = [flags, cs, eip]
        code = bytes(uc.mem_read(self._code_address() - 2, 2))
        if intno in (8, 10, 11, 12, 13, 14, 17) and code != bytes([0xCD, intno]):
            words.append(0)  # (a fault's error code; INT n pushes none)
        size = 4 if wide else 2
        sp = r(UC_X86_REG_ESP) if big_stack else r(UC_X86_REG_SP)
        for value in words:
            sp = (sp - size) & (0xFFFFFFFF if big_stack else 0xFFFF)
            uc.mem_write(ss_base + sp, (value & (1 << 8 * size) - 1).to_bytes(size, "little"))
        uc.reg_write(UC_X86_REG_ESP if big_stack else UC_X86_REG_SP, sp)
        cleared = 0x4100 | (0x200 if kind in (0x86, 0x8E) else 0)  # TF, NT; IF for a gate
        uc.reg_write(UC_X86_REG_EFLAGS, flags & ~cleared)
        uc.reg_write(UC_X86_REG_CS, selector)
        uc.reg_write(UC_X86_REG_EIP, target)
        return True

    def protection_fault(self) -> bool:
        """A general protection fault at the instruction a code hook stands at (for what
        Unicorn does not check: segment limits, read-only segments)."""
        return self._deliver_pm(self.uc, 13)

    def _intr(self, uc: Uc, intno: int, _user: object) -> None:
        r = uc.reg_read
        ah = r(UC_X86_REG_AH)
        if self.event_wait_over and intno == 0x15 and r(UC_X86_REG_AX) == 0x8300:
            # ("set event wait interval": the wait's flag byte at ES:BX set at once; IBM's
            # beep before its setup waits on it, and no RTC interrupt ends it here)
            uc.mem_write((r(UC_X86_REG_ES) << 4) + (r(UC_X86_REG_BX) & 0xFFFF), b"\x80")
        if intno in (0, 8) and self._div_overflow(uc):
            pc = self._code_address()
            if pc not in self.div_sites:
                self.div_sites.add(pc)
                self.div_new.append(pc)
                self._want_hook("div_guard")
            return
        idt_limit = r(UC_X86_REG_IDTR)[2]
        if self.kbc_reset_in_place and idt_limit < intno * (8 if r(UC_X86_REG_CR0) & 1 else 4) + 3:
            # an interrupt outside the table: the CPU shuts down and the board resets it
            # (Phoenix NuBIOS 4.02 returns from protected mode with LIDT 0:0 and INT 1)
            self.cpu_reset_pending = True
            uc.emu_stop()
            return
        if r(UC_X86_REG_CR0) & 1 and self._deliver_pm(uc, intno):
            return
        if intno == 8 and r(UC_X86_REG_CR0) & 1 and self.kbc_reset_in_place:
            # the double fault has no usable gate either, so the CPU shuts down and the board
            # resets itself (C386SX v1.0 leaves its protected-mode memory pass with a
            # deliberate triple fault; the gate for vector 8 holds a RAM-test pattern)
            self.cpu_reset_pending = True
            uc.emu_stop()
            return
        if intno == 0x13 and self.bootstrap and self.boot_without_disk and self.boot_failures < 200:
            self.boot_failures += 1
            self.uc.reg_write(UC_X86_REG_AX, 0x8000 | r(UC_X86_REG_AL))  # timeout: not ready
            self._set_cf(True)
            return
        if intno == 0x18 and self.bootstrap and self.boot_without_disk:
            # nothing to boot from: the ROM's own message, and what it offers then (NEC's
            # Phoenix starts the setup asked for with F1 only after this)
            if self._deliver(uc, intno):
                return
        if intno in (0x13, 0x18) and self.bootstrap:  # loading the operating system
            self.stopped_reason = "booting (INT 19h)"
            raise Stop()
        if intno in (0x13, 0x14, 0x15, 0x17) and self._deliver(uc, intno):
            return
        if intno in self.rom_services and self._deliver(uc, intno):
            return
        # (the tick of the ROM's own INT 08h: ServerWorks' POST shows its logo from there)
        if intno == 0x1C and (self.timer_irq or self.tick_waits) and self._deliver(uc, intno):
            return
        if intno == 0x1A and ah == 0xB1:  # PCI BIOS: the ROM's own services (Fujitsu-Siemens
            if self._deliver(uc, intno):  # D1185 looks for its audio device by class until
                return  # "not found"); without them nothing is found
            uc.reg_write(UC_X86_REG_AH, 0x86)
            self._set_cf(True)
            return
        if intno == 0x19:  # end of POST: the ROM's bootstrap may still run setup (MR BIOS
            self.bootstrap = True  # does); it ends at the first disk access
            if self._deliver(uc, intno):
                return
            self.stopped_reason = "booting (INT 19h)"
            raise Stop()
        if intno == 0x10:
            (self._int10_paged if self.text_pages else self._int10)(ah)
            self._start_typing()
        elif intno == 0x16 and self.bios_keyboard:
            self.key_gap = 0  # asking for a key: its INT 09h handler has finished
            self.irq1_in_service = False
            # keys typed on the keyboard (press_keys) go through the ROM's own INT 09h/16h and
            # its key buffer; only when nothing is left to type does a wait end the run
            head, tail = struct.unpack("<HH", uc.mem_read(0x41A, 4))
            if head == tail and not self.kbc_queue and ah in (0, 1, 0x10, 0x11):
                # the program is ready for the next key when it waits for one, or keeps
                # looking: a single look may be a check while it redraws (a key there
                # would be taken as "stop drawing"), a person presses once the screen stands
                self.idle_looks += 1
                if ah in (0, 0x10) or self.idle_looks >= IDLE_LOOKS:
                    self.key_wanted = True
                    self.key_wait_blocking = ah in (0, 0x10)
                    self.key_idle = 0
                    if self.irq_hook is None and self.hw_keys:
                        self._want_hook("irq_hook")
            # only releases left to type: they make no key, so the program has nothing to read
            makes = any(b < 0x80 and b not in (0xE0, 0xE1) for b in self.hw_keys)
            # (a keyboard's reply nobody reads, e.g. FAh for "set LEDs", is no key either)
            pending = any(b not in KBC_REPLIES for b in self.kbc_queue)
            if makes or pending or head != tail or ah not in (0, 1, 0x10, 0x11):
                self.key_polls = 0
                if self._deliver(uc, 0x16):
                    return
            if ah in (0x00, 0x10):
                self.stopped_reason = "waiting for a key"
                raise Stop()
            self.key_polls += 1
            if self.key_polls > 200:
                self.stopped_reason = "polling the keyboard"
                raise Stop()
            self._set_zf(True)
        elif intno == 0x16:
            # Keys arrive like a person typing: one at a time, while the program waits. A
            # status check (AH=01) only reports a key once the program polls in a loop, so
            # routines that flush type-ahead before reading do not discard the keys.
            if ah in (0x00, 0x10):
                self.key_polls = 0
                if not self.keys:
                    self.stopped_reason = "waiting for a key"
                    raise Stop()
                self._note_post_screen()
                uc.reg_write(UC_X86_REG_AX, self.keys.pop(0))
            elif ah in (0x01, 0x11):
                self.key_polls += 1
                if not self.keys:
                    if self.key_polls > 200:
                        self.stopped_reason = "polling the keyboard"
                        raise Stop()
                    self._set_zf(True)
                elif self.key_polls < 3:
                    self._set_zf(True)
                else:
                    self._note_post_screen()
                    uc.reg_write(UC_X86_REG_AX, self.keys[0])
                    self._set_zf(False)
            elif ah in (0x02, 0x12):
                uc.reg_write(UC_X86_REG_AL, 0)
        elif intno == 0x11:
            uc.reg_write(UC_X86_REG_AX, 0x0021)
        elif intno == 0x12:
            uc.reg_write(UC_X86_REG_AX, 640)
        elif intno == 0x1A:
            if ah == 0:  # timer ticks keep running, so code waiting for a tick continues
                self.ticks += 1
                uc.reg_write(UC_X86_REG_CX, self.ticks >> 16)
                uc.reg_write(UC_X86_REG_DX, self.ticks & 0xFFFF)
                uc.reg_write(UC_X86_REG_AL, 0)
            elif ah == 2:  # RTC time (BCD) from CMOS, the seconds running as on the ports
                # (AMI's Hi-Flex POST waits through INT 1Ah for the seconds to change; with
                # them standing still it took the clock for stopped and its setup showed the
                # date as Dec 31,1948 or 0000)
                uc.reg_write(UC_X86_REG_CH, self.cmos[4])
                uc.reg_write(UC_X86_REG_CL, self.cmos[2])
                uc.reg_write(UC_X86_REG_DH, self._rtc_seconds())
            elif ah == 4:  # RTC date (BCD) from CMOS
                uc.reg_write(UC_X86_REG_CH, self.cmos[0x32])
                uc.reg_write(UC_X86_REG_CL, self.cmos[9])
                uc.reg_write(UC_X86_REG_DH, self.cmos[8])
                uc.reg_write(UC_X86_REG_DL, self.cmos[7])
            elif ah == 3:  # set the RTC time (BCD) in CMOS
                self.cmos[4], self.cmos[2] = r(UC_X86_REG_CH), r(UC_X86_REG_CL)
                self.cmos[0] = r(UC_X86_REG_DH)
            elif ah == 5:  # set the RTC date (BCD) in CMOS (AMI's Hi-Flex POST puts the BIOS
                # date there when the CMOS date is invalid; without it the setup showed day 0,
                # "Dec 31,1948")
                self.cmos[0x32], self.cmos[9] = r(UC_X86_REG_CH), r(UC_X86_REG_CL)
                self.cmos[8], self.cmos[7] = r(UC_X86_REG_DH), r(UC_X86_REG_DL)
                if self.late_bios and self.cmos[0x32] == 0x19 and self.cmos[9] < 0x80:
                    # (a BIOS of those years windows the century in its own INT 1Ah: Hi-Flex
                    # POSTs of 2001 set their date as 19/01 and showed "May 14,1901")
                    self.cmos[0x32] = 0x20
            self._set_cf(False)
        elif intno == 0x15 and ah == 0x88:  # extended memory size in KB
            uc.reg_write(UC_X86_REG_AX, self.cmos[0x17] | self.cmos[0x18] << 8)
            self._set_cf(False)
        elif intno in (0x13, 0x15, 0x17, 0x14):
            uc.reg_write(UC_X86_REG_AH, 0x86 if intno == 0x15 else 0x80)
            self._set_cf(True)
        elif intno >= 0x20 and intno not in (0x21, 0x2F, 0x33):
            # other software interrupts go to the handler the ROM installed, e.g. MR BIOS
            # enters its unpacked setup program with INT C0h; without one they are ignored
            self._deliver(uc, intno)
        # all other interrupts: ignored

    def _int10_paged(self, ah: int) -> None:
        """INT 10h with text_pages: some functions take a page in BH, the others use the one
        shown, which a mode set (page 0) and AH = 05h choose."""
        shown = self.page
        if ah == 0x00:
            shown = self.page = 0
            if not self.uc.reg_read(UC_X86_REG_AL) & 0x80:
                self.uc.mem_write(VRAM, b"\x20\x07" * (8 * PAGE_SIZE // 2))
        elif ah == 0x05:
            shown = self.uc.reg_read(UC_X86_REG_AL) & 7
            self.uc.mem_write(0x44E, struct.pack("<H", shown * PAGE_SIZE))
            self.uc.mem_write(0x462, bytes([shown]))
        elif ah in PAGED_CALLS:
            self.page = self.uc.reg_read(UC_X86_REG_BH) & 7
        self._int10(ah)
        self.page = shown
        if ah == 0x0F:
            self.uc.reg_write(UC_X86_REG_BH, shown)

    def _int10(self, ah: int) -> None:
        r, uc = self.uc.reg_read, self.uc
        if ah == 0x00:  # mode set: ROM font and palette, blinking on; AL bit 7 keeps the screen
            if not r(UC_X86_REG_AL) & 0x80:
                self._note_cleared_screen()
                self._clear_screen(0x07)
                for plane in self.vga_planes:  # graphics memory too
                    plane[:] = bytes(len(plane))
                if not self._smram_in_view():  # and what a program reads back of it (ec41e0
                    self.uc.mem_write(0xA0000, bytes(0x10000))  # keeps its text above A9600)
            # the mode's register values: all planes written, write mode 0, no set/reset
            self.vga_seq[2:4] = b"\x0f\0"
            self.font_loaded = set()
            self.vga_gc[0:9] = bytes([0, 0, 0, 0, 0, 0, 0x05, 0x0F, 0xFF])
            self._set_cursor(0, 0)
            self.uc.mem_write(FONT_PLANE, bytes(256 * 32))
            self.palette_regs, self.dac, self.blink = list(DEFAULT_PALETTE), list(DEFAULT_DAC), True
            self.dac_pages, self.dac_page = False, 0
            self.char_height = {200: 8, 350: 14}.get(self.scan_lines, 16)
            # the BIOS data area describes the mode (programs look there rather than ask);
            # of the graphics modes the 16-color ones are kept in the planes (screen())
            mode = self.video_mode = r(UC_X86_REG_AL) & 0x7F
            if self.icl and mode != 7:
                # the equipment word's display type, as a VGA BIOS notes it (80 x 25 color): ICL's
                # POST has noted a monochrome card before it runs the video ROM
                display = self.uc.mem_read(0x410, 1)[0] & ~0x30 | 0x20
                self.uc.mem_write(0x410, bytes([display]))
            self.uc.mem_write(0x449, bytes([mode]) + struct.pack("<HH", COLS, 0x1000))
            self.uc.mem_write(0x463, struct.pack("<H", 0x3B4 if mode == 7 else 0x3D4))
            self.uc.mem_write(0x484, bytes([ROWS - 1, self.char_height, 0]))
            if mode in PLANAR_MODES:
                # the graphics font vector, INT 43h, as a VGA BIOS sets it for the mode (Biostar
                # bi98118m's Hi-Flex setup draws in mode 12h with the font INT 43h points to:
                # left at the system BIOS's own vector, into code, every letter came out solid)
                height = {200: 8, 350: 14}.get(PLANAR_MODES[mode][1], 16)
                self.uc.mem_write(
                    0x43 * 4, struct.pack("<HH", self._font_addr(height) & 0xFFFF, 0xC000)
                )
        elif ah == 0x02:
            self._set_cursor(r(UC_X86_REG_DL), r(UC_X86_REG_DH))
        elif ah == 0x03:
            col, row = self._cursor()
            uc.reg_write(UC_X86_REG_DX, row << 8 | col)
            uc.reg_write(UC_X86_REG_CX, 0x0607)
        elif ah in (0x06, 0x07):
            if r(UC_X86_REG_AL) == 0 and r(UC_X86_REG_CX) == 0 and r(UC_X86_REG_DH) >= ROWS - 1:
                self._note_cleared_screen()  # (the whole screen cleared)
            self._scroll(
                r(UC_X86_REG_AL),
                r(UC_X86_REG_BH),
                r(UC_X86_REG_CH),
                r(UC_X86_REG_CL),
                r(UC_X86_REG_DH),
                r(UC_X86_REG_DL),
                ah == 0x06,
            )
        elif ah == 0x08:
            col, row = self._cursor()
            ch, attr = uc.mem_read(self._page_start() + (row * COLS + col) * 2, 2)
            uc.reg_write(UC_X86_REG_AX, attr << 8 | ch)
        elif ah in (0x09, 0x0A):
            col, row = self._cursor()
            ch, attr = r(UC_X86_REG_AL), r(UC_X86_REG_BL) if ah == 0x09 else None
            for i in range(r(UC_X86_REG_CX)):
                pos = row * COLS + col + i
                if pos >= COLS * ROWS:
                    break
                self._put(pos % COLS, pos // COLS, ch, attr)
        elif ah in (0x0C, 0x0D) and self.video_mode in PLANAR_MODES:
            # write / read a pixel in the 16-color modes (Quadtel draws its logo with them and
            # follows the outline back by reading pixels)
            x, y = r(UC_X86_REG_CX), r(UC_X86_REG_DX)
            width, height = PLANAR_MODES[self.video_mode]
            if x < width and y < height:
                off, bit = y * (width // 8) + x // 8, 0x80 >> (x & 7)
                if ah == 0x0D:
                    color = sum(1 << p for p in range(4) if self.vga_planes[p][off] & bit)
                    uc.reg_write(UC_X86_REG_AX, r(UC_X86_REG_AX) & 0xFF00 | color)
                else:
                    color = r(UC_X86_REG_AL)
                    for p in range(4):
                        v = self.vga_planes[p][off]
                        if color & 0x80:  # bit 7: XOR into the screen
                            v ^= bit if color >> p & 1 else 0
                        else:
                            v = v | bit if color >> p & 1 else v & ~bit & 0xFF
                        self.vga_planes[p][off] = v
            elif ah == 0x0D:
                uc.reg_write(UC_X86_REG_AX, r(UC_X86_REG_AX) & 0xFF00)
        elif ah == 0x0E:
            self._teletype(r(UC_X86_REG_AL), None)
        elif ah == 0x0F:  # the mode set last (a program may switch back to text only if asked)
            uc.reg_write(
                UC_X86_REG_AX, COLS << 8 | (self.video_mode if self.video_mode is not None else 3)
            )
            uc.reg_write(UC_X86_REG_BH, 0)
        elif ah == 0x13:
            al, attr = r(UC_X86_REG_AL), r(UC_X86_REG_BL)
            n, row, col = r(UC_X86_REG_CX), r(UC_X86_REG_DH), r(UC_X86_REG_DL)
            addr = (r(UC_X86_REG_ES) << 4) + r(UC_X86_REG_BP)
            data = uc.mem_read(addr, n * (2 if al & 2 else 1))
            save = self._cursor()
            self._set_cursor(col, row)
            for i in range(n):
                ch = data[i * 2] if al & 2 else data[i]
                a = data[i * 2 + 1] if al & 2 else attr
                # BEL, BS, CR and LF are control characters here too (Phoenix 1.10's setup
                # writes its lines with CR LF in one string)
                self._teletype(ch, a)
            if not al & 1:
                self._set_cursor(*save)
        elif r(UC_X86_REG_AX) == 0x1130:  # font information: ES:BP, bytes per char, rows - 1
            height = {2: 14, 3: 8, 4: 8, 5: 14, 6: 16, 7: 16}.get(
                r(UC_X86_REG_BH), self.char_height
            )
            addr = self._font_addr(height) + (
                0x400 if r(UC_X86_REG_BH) == 4 else 0
            )  # 4: upper half
            uc.reg_write(UC_X86_REG_ES, addr >> 4)
            uc.reg_write(UC_X86_REG_BP, addr & 0xF)
            uc.reg_write(UC_X86_REG_CX, self.char_height)
            uc.reg_write(UC_X86_REG_DL, ROWS - 1)
        elif ah == 0x11:
            self._int10_font(r(UC_X86_REG_AL))
        elif r(UC_X86_REG_AX) == 0x4F01 and self.vbe_info:  # mode information: 640x480, 256 colors
            info = struct.pack("<HBBHHHHIH", 0x1B, 7, 0, 64, 64, 0xA000, 0, 0, 640)
            info += struct.pack("<HHBBBBBBBB", 640, 480, 8, 16, 1, 8, 1, 4, 0, 1)
            uc.mem_write((r(UC_X86_REG_ES) << 4) + r(UC_X86_REG_DI), info.ljust(256, bytes(1)))
            uc.reg_write(UC_X86_REG_AX, 0x004F)
        elif ah == 0x4F and self.svga is not None:
            self._svga(r(UC_X86_REG_AL))
        elif r(UC_X86_REG_AX) in (0x4F02, 0x4F05) and self.vbe_info:  # its mode, its bank: done
            uc.reg_write(UC_X86_REG_AX, 0x004F)  # (r105 draws its logo over segment 0 otherwise)
        elif ah == 0x10:
            self._int10_palette(r(UC_X86_REG_AL))
        elif ah == 0x12 and r(UC_X86_REG_BL) == 0x30:  # scan lines for the next mode set
            self.scan_lines = {0: 200, 1: 350, 2: 400}.get(r(UC_X86_REG_AL), 400)
            uc.reg_write(UC_X86_REG_AL, 0x12)
        elif ah == 0x12:
            uc.reg_write(UC_X86_REG_BL, 0x03)  # EGA/VGA present, 256 KB
            uc.reg_write(UC_X86_REG_BH, 0)
        elif ah == 0x1A:
            uc.reg_write(UC_X86_REG_AL, 0x1A)
            uc.reg_write(UC_X86_REG_BX, 0x0008)  # VGA color

    def _svga(self, function: int) -> None:
        """VESA's BIOS extensions for the one mode a Dell's setup draws in: 103h, 800 x 600 in 256
        colors through the window at A0000, in banks of 64 KB."""
        r, uc, svga = self.uc.reg_read, self.uc, self.svga
        assert svga is not None
        done = 0x004F
        if function == 0x02 and r(UC_X86_REG_BX) & 0x1FF == 0x103:
            svga[:] = bytes(len(svga))
            self.svga_bank, self.video_mode = 0, SVGA_MODE
            uc.mem_write(0xA0000, bytes(0x10000))
            self._patch_msr_reads()  # (the setup, just unpacked, reads the bus clock)
        elif function == 0x01 and r(UC_X86_REG_CX) & 0x1FF == 0x103:
            width, height = SVGA_SIZE
            # (the bank function to call directly: mov ax,4F05h / int 10h / retf)
            rom = self._video_rom_at()
            window = rom << 12 | SVGA_WINDOW
            uc.mem_write(rom + SVGA_WINDOW, bytes.fromhex("B8054FCD10CB"))
            info = struct.pack("<HBBHHHHIH", 0x1B, 7, 0, 64, 64, 0xA000, 0, window, width)
            info += struct.pack("<HHBBBBBBBB", width, height, 8, 16, 1, 8, 1, 4, 0, 1)
            uc.mem_write((r(UC_X86_REG_ES) << 4) + r(UC_X86_REG_DI), info.ljust(256, bytes(1)))
        elif function == 0x03:
            uc.reg_write(UC_X86_REG_BX, 0x103 if self.video_mode == SVGA_MODE else self.video_mode)
        elif function == 0x05 and r(UC_X86_REG_BH) == 0:
            self._keep_bank()
            self.svga_bank = r(UC_X86_REG_DX) & 7
            start = self.svga_bank << 16
            uc.mem_write(0xA0000, bytes(svga[start : start + 0x10000]))
        else:
            done = 0x014F
        uc.reg_write(UC_X86_REG_AX, done)

    def _keep_bank(self) -> None:
        assert self.svga is not None
        start = self.svga_bank << 16
        self.svga[start : start + 0x10000] = self.uc.mem_read(0xA0000, 0x10000)

    def picture(self) -> Image.Image | None:
        """What an 800 x 600 setup has drawn; None in any other mode."""
        if self.svga is None or self.video_mode != SVGA_MODE:
            return None
        self._keep_bank()
        image = Image.frombytes("P", SVGA_SIZE, bytes(self.svga[: SVGA_SIZE[0] * SVGA_SIZE[1]]))
        image.putpalette([v * 255 // 63 for color in self.dac for v in color])
        return image.convert("RGB")

    def _int10_font(self, al: int) -> None:
        """INT 10h, AH = 11h: a program loads characters of its own (AL = 00h or 10h: CX of
        them from DX on, BH lines each, at ES:BP) over the ROM's font in block BL, or the ROM's
        again (01h/11h 8x14, 04h/14h 8x16), or selects the blocks shown (03h). Only fonts as
        high as the mode's: the others would change the number of rows."""
        r, uc = self.uc.reg_read, self.uc
        kind, height, block = al & 0xEF, self.char_height, r(UC_X86_REG_BL)
        if kind == 0x03:
            self.vga_seq[3] = block
            return
        if self._smram_in_view() or block > 7 or self.video_mode in PLANAR_MODES:
            return
        plane = FONT_PLANE + FONT_BLOCKS[block]
        if {0x01: 14, 0x04: 16}.get(kind) == height:
            uc.mem_write(plane, bytes(256 * 32))  # (empty: see _font())
        elif kind == 0x00 and r(UC_X86_REG_BH) == height:
            first, table = r(UC_X86_REG_DX), (r(UC_X86_REG_ES) << 4) + r(UC_X86_REG_BP)
            for i in range(min(r(UC_X86_REG_CX), 256 - first)):
                glyph = bytes(uc.mem_read(table + i * height, height))
                uc.mem_write(plane + 32 * (first + i), glyph.ljust(32, bytes(1)))
                self.font_loaded.add((plane - FONT_PLANE >> 5) + first + i)

    def _int10_palette(self, al: int) -> None:
        r, uc = self.uc.reg_read, self.uc
        table = (r(UC_X86_REG_ES) << 4) + r(UC_X86_REG_DX)
        if al == 0x00:  # one palette register
            self.palette_regs[r(UC_X86_REG_BL) & 0x0F] = r(UC_X86_REG_BH) & 0x3F
        elif al == 0x02:  # all 16 (+ overscan)
            self.palette_regs = [v & 0x3F for v in uc.mem_read(table, 16)]
        elif al == 0x03:  # BL=0: attribute bit 7 is a bright background, BL=1: blinking
            self.blink = bool(r(UC_X86_REG_BL) & 1)
        elif al == 0x10:  # one DAC register
            self.dac[r(UC_X86_REG_BX) & 0xFF] = (
                r(UC_X86_REG_DH) & 0x3F,
                r(UC_X86_REG_CH) & 0x3F,
                r(UC_X86_REG_CL) & 0x3F,
            )
        elif al == 0x12:  # a block of DAC registers
            start, count = r(UC_X86_REG_BX) & 0xFF, r(UC_X86_REG_CX)
            data = uc.mem_read(table, 3 * min(count, 256 - start))
            for i in range(len(data) // 3):
                self.dac[start + i] = tuple(v & 0x3F for v in data[3 * i : 3 * i + 3])
        elif al == 0x13 and r(UC_X86_REG_BL) == 0:  # DAC pages of 64 or 16 colors
            self.dac_pages = bool(r(UC_X86_REG_BH) & 1)
        elif al == 0x13 and r(UC_X86_REG_BL) == 1:
            self.dac_page = r(UC_X86_REG_BH) & 0x0F

    def _palette(self) -> list[tuple[int, ...]]:
        """The 16 colors as RGB, through the palette registers and the DAC's page."""
        mask, page = (0x0F, self.dac_page << 4) if self.dac_pages else (0x3F, 0)
        return [tuple(v * 255 // 63 for v in self.dac[p & mask | page]) for p in self.palette_regs]

    def _vga_read(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        """A read loads the latches (what the program gets: only with planes_read_back)."""
        if self._smram_in_view():
            return
        if self.planes_read_back and self.video_mode in PLANAR_MODES:
            start = addr & 0xFFFF
            uc.mem_write(addr, bytes(self.vga_planes[self.vga_gc[4] & 3][start : start + size]))
        off = (addr + size - 1) & 0xFFFF
        self.vga_latch = [p[off] for p in self.vga_planes]

    def _vga_write(
        self, uc: Uc, access: int, addr: int, size: int, value: int, _user: object
    ) -> None:
        if self._smram_in_view():
            return
        if self.video_mode not in PLANAR_MODES:
            if self.vga_seq[2] == 0x04:  # (only plane 2 selected: that of the fonts)
                self.font_loaded.add((addr & 0xFFFF) >> 5)
            return
        gc, mask = self.vga_gc, self.vga_seq[2]
        mode, func, bitmask = gc[5] & 3, gc[3] >> 3 & 3, gc[8]
        for i in range(size):
            off, v = (addr + i) & 0xFFFF, value >> 8 * i & 0xFF
            for p in range(4):
                if not mask >> p & 1:
                    continue
                latch = self.vga_latch[p]
                if mode == 1:  # copy the latches
                    self.vga_planes[p][off] = latch
                    continue
                if mode == 0:
                    d = (0xFF if gc[0] >> p & 1 else 0) if gc[1] >> p & 1 else _rotate(v, gc[3])
                    bm = bitmask
                elif mode == 2:
                    d, bm = (0xFF if v >> p & 1 else 0), bitmask
                else:
                    d, bm = (0xFF if gc[0] >> p & 1 else 0), _rotate(v, gc[3]) & bitmask
                d = (
                    d & latch
                    if func == 1
                    else d | latch if func == 2 else d ^ latch if func == 3 else d
                )
                self.vga_planes[p][off] = d & bm | latch & ~bm & 0xFF

    def _graphics_screen(self) -> Screen:
        """A 16-color graphics screen read back as text: the 8x16 VGA font, in rows of 16
        pixels or (480-line setups with 25 rows) of 19 pixels starting a few lines down; the
        grid with the most exactly recognised characters is used."""
        width, height = PLANAR_MODES[self.video_mode]
        if self.graphics_font is not None:  # the program's own font: one cell per glyph
            font, h = self.graphics_font
            font = font[: 256 * h].ljust(256 * h, bytes(1))
            pitch = self.graphics_pitch or h
            grids = [(pitch, top, (height - top) // pitch) for top in range(4)]
        else:
            font, h = FONTS[16], 16
            grids = [(16, 0, height // 16)]
            if height == 480:
                grids += [(19, top, 25) for top in range(4)]
        best: tuple[Screen, int, tuple[int, int, int]] | None = None
        if self.graphics_grid in grids:  # the grid of earlier screens, if it fits this one too
            grids = [self.graphics_grid] + [g for g in grids if g != self.graphics_grid]
        hits = []
        for grid in grids:
            screen, exact_hits = self._read_cells(width, *grid, font, h)
            hits.append(exact_hits)
            if best is None or exact_hits > best[1]:
                best = (screen, exact_hits, grid)
            if grid == self.graphics_grid and exact_hits >= grid[2] * (width // 8) * GOOD_GRID:
                break
        else:  # remembered when it beats the others clearly (blank cells match on any grid)
            assert best is not None
            runner_up = sorted(hits)[-2] if len(hits) > 1 else 0
            if best[1] >= 2 * runner_up and best[1] >= best[0].rows * (width // 8) * GOOD_GRID:
                self.graphics_grid = best[2]
        assert best is not None
        s = best[0]
        s.font, s.blink, s.char_height = font, False, h
        # the picture is made when the screen is rendered (most captures only need the text)
        planes = [bytes(p) for p in self.vga_planes]
        palette = self._palette()
        s.image_factory = lambda: _planes_image(planes, palette, width, height)
        s.palette = self._palette()
        if not any(any(c) for c in s.palette):
            s.palette = [tuple(v * 255 // 63 for v in DEFAULT_DAC[p]) for p in DEFAULT_PALETTE]
        return s

    def _graphics_image(self, width: int, height: int) -> Any:
        """The planes as a picture, in the program's palette."""
        palette = self._palette()
        return _planes_image(self.vga_planes, palette, width, height)

    def _read_cells(
        self, width: int, pitch: int, top: int, rows: int, font: bytes, h: int
    ) -> tuple[Screen, int]:
        """Each 8xh cell (two colors at most) matched against the font."""
        exact, glyphs = _glyph_table(font, h)
        cols, stride, planes = width // 8, width // 8, self.vga_planes
        s, hits = Screen(cols, rows), 0
        for row in range(rows):
            for col in range(cols):
                base = (row * pitch + top) * stride + col
                cell = [bytes(planes[p][base : base + h * stride : stride]) for p in range(4)]
                if all(c.count(c[0]) == h and c[0] in (0, 0xFF) for c in cell):  # one color
                    color = sum(1 << p for p in range(4) if cell[p][0])
                    s.put(col, row, 0x20, color << 4)
                    continue
                pixels = []  # h lines of 8 colors
                for y in range(h):
                    b = [cell[p][y] for p in range(4)]
                    pixels.append(
                        [
                            (b[0] >> 7 - x & 1)
                            | (b[1] >> 7 - x & 1) << 1
                            | (b[2] >> 7 - x & 1) << 2
                            | (b[3] >> 7 - x & 1) << 3
                            for x in range(8)
                        ]
                    )
                counts: dict[int, int] = {}
                for line in pixels:
                    for c in line:
                        counts[c] = counts.get(c, 0) + 1
                if len(counts) == 1:
                    s.put(col, row, 0x20, next(iter(counts)) << 4)
                    continue
                bg, fg = sorted(counts, key=counts.__getitem__, reverse=True)[:2]
                bits = 0
                for line in pixels:  # pixels of the foreground color (others: background)
                    for c in line:
                        bits = bits << 1 | (c == fg)
                lines = [bits >> 8 * (h - 1 - y) & 0xFF for y in range(h)]
                box = _box_char(lines)  # frames: CP437 line characters, whatever font drew them
                if box is not None:
                    s.put(col, row, box, bg << 4 | fg)
                    hits += 1
                    continue
                ch = exact.get(bits)
                full = (1 << 8 * h) - 1
                if ch is None and (bits ^ full) in exact:
                    ch, fg, bg = exact[bits ^ full], bg, fg
                if ch is not None:
                    hits += 1
                else:
                    distance = [(g ^ bits).bit_count() for g in glyphs]  # the nearest glyph
                    ch = min(range(256), key=distance.__getitem__)
                s.put(col, row, ch, bg << 4 | fg)
        return s, hits

    def _pm_offset(self, port: int) -> int | None:
        """Offset of port in the power management I/O space: an ICH's (base at LPC 40h, 128
        ports) or a PIIX4's (base at function 3 40h, 64 ports; its GPI at 30h: PIIX4_GPI)."""
        if (space := self.io_bases.get("pm")) is None:
            space = self.io_bases["pm"] = self._pm_space()
        if space[1]:
            if self.sis630 and self.smbus_base is not None and 0 <= port - self.smbus_base < 16:
                return None  # (its SMBus host)
            base, size = space
            return port - base if base and 0 <= port - base < size else None
        if self.via_pm_base and 0 <= port - self.via_pm_base < 0x100:
            if self.smbus_base is not None and 0 <= port - self.smbus_base < 16:
                return None  # (the SMBus host the BIOS put there: s26r26's at 5000h)
            return port - self.via_pm_base
        return None

    def _piix4_function(self) -> bytearray | None:
        """A PIIX4's power management function: 7.3, on Acer's x5-r01b4 2.3."""
        for at in ((7, 3), (2, 3)) if not self.release_smi else ((1, 3),):
            pm = self.pci_devices.get(at)
            if pm is not None and pm[0:4] == bytes((0x86, 0x80, 0x13, 0x71)):
                return pm
        return None

    def _piix4_pm(self) -> bool:
        """The power management I/O space is a PIIX4's (no ICH LPC bridge)."""
        lpc = self.pci_devices.get((31, 0))
        no_lpc = lpc is None or lpc[0:2] != bytes((0x86, 0x80))
        return no_lpc and self._piix4_function() is not None

    def _sis_rtc_bank(self) -> bytearray | None:
        """What ports 70h and 71h reach on a SiS 630 or 96x: its LPC bridge's register 48h, bit 6
        the automatic power control registers, bit 7 the upper 128 bytes of the CMOS RAM. None:
        the lower ones, with the clock (which Fujitsu Siemens D1875's POST spoiled otherwise)."""
        if not self.sis_pm:
            return None
        control = self.pci_devices[(1, 0) if self.sis630 else (2, 0)][0x48]
        return self.sis_apc if control & 0x40 else self.cmos_hi if control & 0x80 else None

    def _sis_pm_space(self) -> tuple[int, int] | None:
        """That of a SiS 5597/5598 or 5595 ISA bridge: at 90h (64 ports; ASUS SP-AX halts when
        its status register at +0 reads bit 8 set). A 630's: at 74h (256 ports)."""
        isa = self.pci_devices.get((1, 0))
        if self.sis_phoenix:  # (a 96x, too)
            return self.pci_devices[(2, 0)][0x75] << 8, 0x80
        if isa is None or isa[0:4] != bytes((0x39, 0x10, 0x08, 0x00)):
            return None
        if self.pci_devices[(0, 0)][0:4] == SIS_630:
            return isa[0x75] << 8, 0x100
        return int.from_bytes(bytes(isa[0x90:0x92]), "little") & 0xFFC0, 0x40

    def _pm_space(self) -> tuple[int, int]:
        """The chipset's power management I/O space for _pm_offset: (base, ports), base 0 when
        not set; (0, 0) where no such chipset is modelled."""
        lpc = self.pci_devices.get((31, 0))
        if lpc is not None and lpc[0:2] == bytes((0x86, 0x80)):
            return int.from_bytes(bytes(lpc[0x40:0x42]), "little") & 0xFF80, 0x80
        if (pm := self._piix4_function()) is not None:
            return int.from_bytes(bytes(pm[0x40:0x42]), "little") & 0xFFC0, 0x40
        if (sis := self._sis_pm_space()) is not None:
            return sis
        via = self.pci_devices.get((17, 0))
        if via is not None and via[0:2] == b"\x06\x11":
            # VT8233 and later (VT8237, VX855): power management I/O base at 88h, 128 ports
            return int.from_bytes(bytes(via[0x88:0x8A]), "little") & 0xFF80, 0x80
        return 0, 0

    def _via_smbus(self, off: int, value: int | None = None) -> int:
        """VT82C686 SMBus host at PM I/O +E0h (as MSI MS-6316's AMI uses it): +E0h status
        (bit 3 busy, bit 4 byte done), +E1h busy (clears once read), +E2h control (a write
        starts), +E4h slave address, +E8h command (the EEPROM offset), +E6h data. Answered from
        the SPD EEPROMs and the other SMBus devices (the monitors: k7asa's setup writes the
        GL520SM at 2Dh). value None: a read."""
        if value is not None:
            self.via_smb[off - 0xE0] = value
            if off == 0xE2:
                address, cmd = self.via_smb[4] >> 1, self.via_smb[8] or self.via_smb[3]
                eeprom = self.spd.get(address, self.smbus_devices.get(address, bytes(256)))
                if not self.via_smb[4] & 1 and address in self.smbus_devices:
                    self._device_store(address, cmd, self.via_smb[6])  # (a byte written)
                elif cmd < len(eeprom):  # (a word's second byte at +E7h)
                    self.via_smb_data, self.via_smb[7] = self._device_word(address, eeprom, cmd)
                else:
                    self.via_smb_data = 0
                self.via_smb_state = 1
            return 0
        if off == 0xE0:
            return {1: 0x08, 2: 0x10}.get(self.via_smb_state, 0)
        if off == 0xE1:
            busy = 0x08 if self.via_smb_state == 1 else 0
            if self.via_smb_state == 1:
                self.via_smb_state = 2
            return busy
        if off == 0xE6:
            return self.via_smb_data
        return self.via_smb[off - 0xE0]

    def _device_word(self, address: int, regs: bytes | bytearray, offset: int) -> tuple[int, int]:
        """What an SMBus device answers at offset and the next: its registers (an SPD EEPROM's
        bytes), the GL520SM's fan counts in the word at 07h, a Winbond's from 20h on."""
        if address == GL520_ADDRESS and offset == 0x07:  # the fan counts
            misc = regs[0x0F]
            fan1, fan2 = (
                min(0xFF, round(480_000 / (rpm << (misc >> shift & 3))))
                for rpm, shift in zip(FAN_RPM, (6, 4))
            )
            return fan1, fan2
        if address in WINBOND_ADDRESSES and offset >= 0x20:  # a Winbond's registers
            return self._smbus_winbond(offset, regs), self._smbus_winbond(offset + 1 & 0xFF, regs)
        return regs[offset], regs[(offset + 1) & 0xFF]

    def _device_store(self, address: int, offset: int, value: int) -> None:
        """A byte written to a (non-SPD) SMBus device's register: kept, but not over the
        GL520SM's readings; a Winbond's fan divisors as those of the 295h monitor."""
        regs = self.smbus_devices[address]
        if address != GL520_ADDRESS or offset not in GL520:  # (readings: the chip's own)
            regs[offset] = value
        if address in WINBOND_ADDRESSES and offset >= 0x20 and offset in self.hwmon_divisors:
            self.hwmon_divisors[offset] = value

    def _smbus_write(self, reg: int, value: int) -> None:
        """SMBus host registers: 0 status (written ones clear bits), 2 control (40h starts the
        command in bits 2-4), 3 command (the EEPROM offset), 4 slave address (bit 0: read),
        5/6 data. Byte and byte-data reads are answered from the SPD EEPROMs; a missing
        device reports a device error. A device outside the SPD addresses that is written
        byte by byte keeps what it was given (Soltek SL-KT600's AMI marks the clock
        generator as set in register 0Ah of the device at 4Eh, else it sets it and resets
        the board, again and again)."""
        if reg == 0:
            self.smbus_block_polls = 0
            self.smbus[0] &= ~value & 0xFF
            if value & 0x80 and self.smbus_block_read:
                self.smbus[7], self.smbus_block_read = (
                    self.smbus_block_read[0],
                    self.smbus_block_read[1:],
                )
                self.smbus[0] |= 0x80
                return
            if (
                value & 0x80
                and self.smbus[2] >> 2 & 7 == 5
                and self.smbus[4] & 1
                and (self.smbus_block_left == 0)
            ):
                self.smbus_block_left = -1  # the last byte of a block read was taken
                self.smbus[0] |= 0x02
                return
            if value & 0x80 and self.smbus_block_left >= 0:
                # a block transfer goes byte by byte on an ICH: each byte cleared from
                # BYTE_DONE (bit 7) is followed by the next one at once (Fujitsu-Siemens D1185
                # writes its clock generator so and waits for each byte), and after the last
                # one the transaction ends with INTR (AMI 852101 clears the last BYTE_DONE and
                # waits for INTR; Dell Dimension 3000's Phoenix counts the bytes itself)
                if self.smbus_block_left > 0:
                    self.smbus_block_left -= 1
                    self.smbus[0] |= 0x80
                else:
                    self.smbus_block_left = -1
                    self.smbus[0] |= 0x02
            return
        self.smbus[reg] = value
        if reg == 2 and value & 0x42 == 0x02:  # KILL ends the transaction: FAILED (bit 4)
            self.smbus[0] = self.smbus[0] & ~0x01 | 0x10  # (D1185 ends its block write so)
            return
        if reg != 2 or not value & 0x40:
            return
        self.smbus_busy = 1
        address, offset = self.smbus[4] >> 1, self.smbus[3]
        if 0x50 <= address <= 0x57 and not self.spd_asked:
            # the DIMM sits in the first socket the BIOS asks for (Fujitsu-Siemens D1372:
            # 54h and 55h only)
            self.spd_asked = True
            self.spd = {address: self.spd.popitem()[1]}
            if self.rdram is not None and self.rdram.channels == 1 and address >= 0x54:
                # an 820 board with SDRAM sockets only, behind its memory translator hub
                # (Gigabyte 6CMC7, 6CXC7: they ask from 54h on; RIMMs are at 50h and 51h)
                self.rdram = None
                self.spd[address] = _spd(self.ram_top >> 20)
        elif (
            self.rdram is not None
            and len(self.spd) < self.rdram.channels
            and 0x50 <= address <= 0x57
        ):
            # RIMMs work in pairs, one on each channel: the second in the next socket asked for
            # (MSI's 850 boards 50h and 52h, others 50h and 51h)
            self.spd.setdefault(address, self.rdram.spd())
        if address == 0x69 and address not in self.smbus_devices:
            self.smbus_devices[address] = bytearray(CLOCK_CHIP)  # always there
        eeprom = self.spd.get(address, self.smbus_devices.get(address))
        if (
            eeprom is None
            and not self.smbus[4] & 1
            and value >> 2 & 7 in (2, 5)
            and not 0x50 <= address <= 0x57
        ):  # (a clock generator, written to)
            eeprom = self.smbus_devices[address] = bytearray(256)
        if eeprom is None:
            self.smbus[0] |= 0x04  # device error
            self.smbus_result, self.smbus_idle = 0x04, 0
            return
        if self.smbus[4] & 1 and value >> 2 & 7 == 5:
            # a block read (the clock generator: Fujitsu-Siemens D1326's Phoenix reads it back
            # after setting it): the byte count in data 0, then each byte in the block data
            # register with BYTE_DONE, INTR after the last one is taken
            count = eeprom[0] if 0 < eeprom[0] <= 32 else 8
            self.smbus[5], data = count, bytes(eeprom[1 : count + 1])
            if self.smbus[0x0D] & 0x02:
                # E32B: the whole block in the buffer at once, INTR (031008s's AMI reads
                # its clock generator so and waits for INTR or an error)
                self.smbus_buffer, self.smbus_buffer_at = data, 0
                self.smbus_block_read, self.smbus_block_left = b"", -1
                self.smbus[0] |= 0x02
                self.smbus_result, self.smbus_idle = 0x02, 0
                return
            self.smbus[7], self.smbus_block_read = data[0], data[1:]
            self.smbus_block_left = 0
            self.smbus[0] |= 0x80
            self.smbus_result, self.smbus_idle = 0, 0
            return
        if self.smbus[4] & 1:
            protocol = value >> 2 & 7
            if protocol == 1:  # byte: the next byte
                # (set only once used: snapshots taken before keep it absent)
                # pylint: disable-next=attribute-defined-outside-init
                offset = self.smbus_next = getattr(self, "smbus_next", 0)
                # pylint: disable-next=attribute-defined-outside-init
                self.smbus_next = (offset + 1) & 0xFF
            self.smbus[5], self.smbus[6] = self._device_word(address, eeprom, offset)
        elif value >> 2 & 7 in (2, 3) and address in self.smbus_devices:  # byte/word data
            self._device_store(address, offset, self.smbus[5])
            if value >> 2 & 7 == 3:  # (b8df12's boot block writes its clock generator's
                # word 9Fh, waits for the reset and reads the word back: bit 2 set = done)
                self._device_store(address, offset + 1 & 0xFF, self.smbus[6])
        if (
            value >> 2 & 7 == 5
            and not self.smbus[4] & 1
            and self.smbus[5] > 1
            and not self.smbus[0x0D] & 0x02  # (E32B: sent from the buffer at once, INTR)
        ):
            # a block written byte by byte: the first byte is out, the rest follow (above)
            self.smbus_block_left = self.smbus[5]  # (and one more BYTE_DONE: the count byte)
            self.smbus[0] |= 0x80
            self.smbus_result, self.smbus_idle = 0, 0
            return
        self.smbus_block_left = -1
        block_written = value >> 2 & 7 == 5 and not self.smbus[4] & 1
        self.smbus[0] |= (
            0x82 if block_written and not self.smbus[0x0D] & 0x02 else 0x02  # done (block
        )  # written: a byte too)
        self.smbus_result, self.smbus_idle = 0x02, 0

    # --- I/O ports --------------------------------------------------------------------------

    def _ich2_gpe1(self) -> bool:
        """An ICH, ICH0 or ICH2 at device 31, whose PM I/O 2Ch-2Dh is GPE1_STS (later ICHs
        have GPE0_EN there)."""
        lpc = self.pci_devices.get((31, 0))
        return lpc is not None and lpc[0:4] in (
            b"\x86\x80\x10\x24",
            b"\x86\x80\x20\x24",
            b"\x86\x80\x40\x24",
            b"\x86\x80\x4c\x24",
        )

    def _via_smi_port(self) -> int:
        """The VIA software SMI command port (power management I/O base + 2Fh: the VT82C686's
        base at function 4 register 48h, VT8233 and later at 88h of function 0), or -1."""
        if (port := self.io_bases.get("smi")) is None:
            port = self.io_bases["smi"] = self._via_smi_lookup()
        return port

    def _via_smi_lookup(self) -> int:
        pm = self.pci_devices.get((7, 4))
        if pm is not None and pm[2:4] == b"\x57\x30":
            base = int.from_bytes(bytes(pm[0x48:0x4A]), "little") & 0xFF80
            return base + 0x2F if base else -1
        isa = self.pci_devices.get((17, 0))
        if isa is not None and isa[0:2] == b"\x06\x11":
            base = int.from_bytes(bytes(isa[0x88:0x8A]), "little") & 0xFF80
            return base + 0x2F if base else -1
        return -1

    def _via_hwmon_index(self, port: int) -> int | None:
        """The VT82C686A hardware-monitor register a port is (function 4: base 70h, on with 74h
        bit 0), or None."""
        if (base := self.io_bases.get("via_hwmon")) is None:
            cfg = self.pci_devices.get((7, 4))
            base = 0
            if cfg is not None and bytes(cfg[0:4]) == b"\x06\x11\x57\x30" and cfg[0x74] & 1:
                base = int.from_bytes(bytes(cfg[0x70:0x72]), "little") & 0xFF80
            self.io_bases["via_hwmon"] = base
        return port - base if base and 0 <= port - base < 0x80 else None

    def _ich_gpio_base(self) -> int:
        """The ICH-ICH5 GPIO I/O base (LPC bridge 58h, on with 5Ch bit 4), or 0 (also when
        ich_gpio_inputs is None)."""
        if self.ich_gpio_inputs is None:
            return 0
        if (base := self.io_bases.get("ich_gpio")) is None:
            cfg, base = self.pci_devices.get((31, 0)), 0
            if (
                cfg is not None
                and cfg[0:2] == b"\x86\x80"
                and int.from_bytes(bytes(cfg[2:4]), "little") in ICH_GPIO_LPC
                and cfg[0x5C] & 0x10
            ):
                base = int.from_bytes(bytes(cfg[0x58:0x5A]), "little") & 0xFFC0
            self.io_bases["ich_gpio"] = base
        return base

    def _ich_gpio_byte(self, off: int) -> int:
        """A GPIO register byte: as written (FFh before), but the level registers (0Ch-0Fh,
        GP_LVL) give ich_gpio_inputs for the pins GP_IO_SEL (04h-07h) makes inputs."""
        if 0x0C <= off < 0x10:
            inputs = self.ich_gpio[off - 8]
            level = (self.ich_gpio_inputs or 0) >> (8 * (off - 0x0C)) & 0xFF
            return (self.ich_gpio[off] & ~inputs | level & inputs) & 0xFF
        return self.ich_gpio[off]

    def _via_pm_base(self) -> int:
        """The VIA south bridge's power management I/O base: the VT82C686's (function 4,
        register 48h) or the VT82C596's (function 3; AMI's VT693 boot block sets it there
        though the 686 is modelled), or 0."""
        if (base := self.io_bases.get("via_pm")) is None:
            base = self.io_bases["via_pm"] = self._via_pm_lookup()
        return base

    def _via_pm_lookup(self) -> int:
        for function in (4, 3):
            cfg = self.pci_devices.get((7, function))
            if cfg is not None and cfg[0:2] == b"\x06\x11":
                base = int.from_bytes(bytes(cfg[0x48:0x4A]), "little") & 0xFF80
                if base:
                    return base
        return 0

    def _mech2_address(self, port: int) -> int:
        """The mechanism #1 address of a configuration access through mechanism #2 (port
        CxRRh: device x, register RR; function and bus from CF8h and CFAh)."""
        return (
            0x80000000
            | self.pci_forward << 16
            | (port >> 8 & 0xF) << 11
            | (self.pci_cse >> 1 & 7) << 8
            | (port & 0xFC)
        )

    def _m7101_write(self, off: int, value: int) -> None:
        """The ALi M7101's SMBus host (Linux i2c-ali15x3): 0 status (written ones clear: idle
        04h, busy 08h, done 10h, device error 20h), 1 control (protocol in bits 4-6: 1 byte,
        2 byte data, 3 word), 2 start (any write), 3 slave address (bit 0: read), 4/5 data,
        7 command. Answered from the SPD EEPROMs and the other SMBus devices."""
        regs = self.m7101
        if off == 0:
            regs[0] = regs[0] & ~value & 0xFF | M7101_IDLE
            return
        if off != 2:
            regs[off] = value & 0xFF
            return
        address, protocol = regs[3] >> 1, regs[1] >> 4 & 7
        device = self.spd.get(address, self.smbus_devices.get(address))
        if device is None:
            regs[0] = M7101_IDLE | 0x20
            return
        if regs[3] & 1:
            regs[4], regs[5] = self._device_word(address, device, regs[7])
        elif address in self.smbus_devices and protocol in (2, 3):
            self._device_store(address, regs[7], regs[4])
            if protocol == 3:
                self._device_store(address, regs[7] + 1 & 0xFF, regs[5])
        regs[0] = M7101_IDLE | 0x10

    def _m7101_acpi_offset(self, port: int, size: int) -> int | None:
        """The offset of a port in the M7101's 64 ACPI ports (base in its 10h), or None. What
        is written reads back; PM1 status (+0, +1) is cleared by writing 1s and reads 0: no
        event (Gateway 0AAQM022 clears bits 0 and 2 of +1 and waits until they read 0)."""
        cfg = self.pci_devices.get(self.m7101_key)
        base = int.from_bytes(bytes(cfg[0x10:0x12]), "little") & 0xFFC0 if cfg else 0
        off = port - base
        return off if base and 0 <= off <= 64 - size else None

    def _chip_smbus_read(self, off: int) -> int | None:
        """A read of a SiS 96x / ALi M1563 SMBus register, or None for the host model's own.
        The end of a transaction the BIOS cleared before it looked comes again when polled (a
        block transfer: once per byte). SiS: its register map, and the end as status bits 3
        and 4 (some boards wait for 18h); the device error is not passed on (POST stops on
        it on others). After the BIOS clears the status register (FFh), the first read gives
        the old answer and the next ones bit 7 as well, until a new transaction starts: MSI
        6567's POST clears it and then polls for bit 7, ASUS's SiS 645 boards read it once."""
        if self.chip_smbus == "m7101":
            return self.m7101[off] if off < 8 else 0xFF
        sis = self.chip_smbus == "sis"
        if sis and off != 0:
            src = SIS_SMBUS_READ.get(off)
            return 0 if src is None else self.smbus[src]
        if off != 0:
            return None
        if (self.chip_smbus_end or self.smbus_block_left >= 0) and not self.smbus[0] & 0x82:
            self.smbus[0] |= 0x82
            self.chip_smbus_end = False
        if sis:
            status = 0x18 if self.smbus[0] & 0x82 else 0
            if self.sis_cleared_reads >= 0:
                if self.sis_cleared_reads:
                    status |= 0x80
                self.sis_cleared_reads += 1
            return status
        return self.smbus[0]

    def _chip_smbus_write(self, off: int, value: int) -> bool:
        """A write to a SiS 96x / ALi M1563 SMBus register: True when handled here (SiS),
        False for the host model (ALi: the VIA layout, with the end owed after a start)."""
        if self.chip_smbus == "m7101":
            if off < 8:
                self._m7101_write(off, value)
            return True
        if self.chip_smbus != "sis":
            if off == 2 and value & 0x40 or off == 7:  # a start, a block byte
                self.chip_smbus_end = True
            return False
        if off == 0 and value == 0xFF:  # status cleared: see _chip_smbus_read (bit 7)
            self.sis_cleared_reads = 0
        dst = SIS_SMBUS_WRITE.get(off)
        if dst is None:
            return True
        if off == 3:  # HOST_CNT: start in bit 4, protocol in bits 0-2
            if value & 0x10:
                self.sis_cleared_reads = -1
            self.chip_smbus_end = self.chip_smbus_end or bool(value & 0x10)
            value = (value & 0x10) << 2 | (value & 0x07) << 2
        elif off == 8:
            self.chip_smbus_end = True
        self._smbus_write(dst, value)
        return True

    def _sio_timer_port(self, port: int) -> bool:
        """Whether the port is the SIO's BIOS timer (see sio_bridge), switched on."""
        cfg = self.sio_bridge
        return cfg is not None and bool(cfg[0x80] & 1) and port == cfg[0x81] << 8 | cfg[0x80] & 0xFC

    def _in(self, uc: Uc, port: int, size: int, _user: object) -> int:
        if port in self.io_reads:
            return self.io_reads[port]
        if self.opti_alias and port in (0x8022, 0x8024):
            port &= 0xFF
        if self.sio_bridge is not None and size > 1 and self._sio_timer_port(port):
            # (64 us a read: Dell's OptiPlex 560/L waits seconds in steps of 128)
            self.sio_timer = max(0, self.sio_timer - 0x40)
            return self.sio_timer
        if port in self.board_chips:
            return self.board_chips[port].read(port)
        if self.usb is not None and (found := self.usb.read(port, size)) is not None:
            return found
        if self.fc_regs is not None and 0xFC20 <= port <= 0xFC2F and size == 1:
            return self.fc_regs.get(self._fc_register(port), 0)
        if self.bank_chip and port in (0x26, 0x27):
            return self.bank_index if port == 0x26 else self.bank_regs[self.bank_index]
        if self.hp_port and size == 1 and port - self.hp_port in (0, 1):
            if port == self.hp_port:
                return self.hp_index
            # (input pins, high: setup's lock switch, at 11h bit 3 or, with 12h bit 4 set, at
            # 14h bit 2; low, Vectra VL's setup shows its values but lets none be changed)
            pins = {0x11: 0x08, 0x14: 0x04}.get(self.hp_index, 0)
            return self.hp_regs[self.hp_index] | pins
        if self.hp_port == 0x96 and port == 0xE0 and size == 1:
            return 0xFC  # (bits 0-1 strap the bus clock, 0 or 2: a memory test jumps astray at 3)
        if port == 0xFC72 and self.wd76c10 and size == 2 and self.wd76c10_open:
            self.wd76c10_toggle ^= 0x8000  # (a POST knows the chip by it: Phoenix 1.10 of 1991)
            return 0x7FFF | self.wd76c10_toggle
        if port in self.wd76c10 and size == 2:
            return self.wd76c10[port] if self.wd76c10_open else 0xFFFF
        if port == 0xEF and self.ec_seen and self.kbc_reset_in_place:
            # the SCAMP's fast CPU reset, by a read (EEh: A20 on; Magnavox's Award BIOS comes
            # back from protected mode so)
            self.cpu_reset_pending = True
            uc.emu_stop()
            return 0xFF
        if port == 0xED and self.ec_index in self.ec_regs:
            return self.ec_regs[self.ec_index]
        if port == 0xEC00 and self.eisa_ca1 is not None:  # (see _eisa_shadow)
            self.eisa_clock ^= 0x20
            return 0xDF | self.eisa_clock
        if port == 0x61:  # (first: delay loops read it millions of times)
            if self.port61_pairs:
                at = self._code_address()  # (of this instruction)
                if uc.mem_read(at - 2, 4) == PORT61_PAIR:
                    return self.port61  # (no refresh between two reads in a row)
            if self.icl and ICL_WAIT.match(uc.mem_read(self._code_address(), 14)):
                # (else each wait for a device that is not there takes half a minute)
                left = uc.reg_read(UC_X86_REG_CX)
                uc.reg_write(UC_X86_REG_CX, max(1, left - ICL_WAIT_STEP + 1) if left else 0)
            self.refresh_reads += 1
            if self.refresh_reads % REFRESH_SLIP or not self.vl82c480:
                self.port61 ^= 0x10  # refresh toggle, used by delay loops
            self.refresh_toggles += 1
            if (
                self.refresh_toggles >= REFRESH_PER_TICK
                and self.timer_irq
                and self.pit0_running
                and not self.irq0_pending
                and not self.pic_mask & 1
                and uc.reg_read(UC_X86_REG_EFLAGS) & 0x200
                and not uc.reg_read(UC_X86_REG_CR0) & 1
            ):
                self.refresh_cut = True  # a tick has passed: the slice ends, IRQ 0 comes
                uc.emu_stop()
            if self.port61 & 1:  # timer 2 gate open: its output (bit 5) changes as it runs
                self.port61 ^= 0x20
                if self.pit2_mode == 0 and self.pit2_one_shot:
                    self._pit_used()
                    over = self.pit_cycles * self.pit_ticks_per_cycle >= (
                        self.pit_reload or 0x10000
                    )
                    self.port61 = self.port61 & 0xDF | (0x20 if over else 0)
                elif self.pit2_mode == 0 and (
                    self.refresh_reads - self.pit2_gate_reads
                    >= (self.pit_reload or 0x10000) / PIT_TICKS_PER_REFRESH
                ):  # (a one-shot whose count is over: it stays high, Olivetti PCS-11)
                    self.port61 |= 0x20
            return self.port61
        if port == 0x40:  # (the timer's counters next: wait loops read them)
            if self.pit0_status is not None:
                status, self.pit0_status = self.pit0_status, None
                return status
            if self.pit0_latch is None:  # not latched: read the running counter
                self.pit0_count = (self.pit0_count - 0x25) & 0xFFFF
                counter = self.pit0_count
            else:
                counter = self.pit0_latch
            if self.pit0_access in (1, 2):  # one byte only (Quadtel 3.05 tests each channel
                self.pit0_latch = None  # by reading its high byte until the counter wraps)
                return counter & 0xFF if self.pit0_access == 1 else counter >> 8
            self.pit0_read_high = not self.pit0_read_high
            if not self.pit0_read_high:
                self.pit0_latch = None
                return counter >> 8
            return counter & 0xFF
        if port == 0x41:
            if self.pit1_latch is None:
                self._pit1_step()
            counter = self.pit1_count if self.pit1_latch is None else self.pit1_latch
            if self.pit1_access == 2:
                self.pit1_latch = None
                return counter >> 8
            if self.pit1_access == 3:
                self.pit1_read_high = not self.pit1_read_high
                if self.pit1_read_high:
                    return counter & 0xFF
            self.pit1_latch = None
            return counter >> 8 if self.pit1_access == 3 else counter & 0xFF
        if port == 0x78 and self.recovery_jumper:
            return 0x5F  # (not set)
        if port == 0x42:
            self._pit_used()
            counter = self._pit_value() if self.pit2_latch is None else self.pit2_latch
            if self.pit2_access in (1, 2):
                self.pit2_latch = None
                return counter & 0xFF if self.pit2_access == 1 else counter >> 8
            self.pit_read_high = not self.pit_read_high
            if not self.pit_read_high:
                self.pit2_latch = None
            return counter >> 8 if not self.pit_read_high else counter & 0xFF
        # HP's AMIBIOS 7 boards (BCM IN845 Rev 1.14) read a hardware-monitor data port
        # and take all ones for a stopped CPU fan, then halt; 00 is "no reading yet"
        if port == 0x0A59:
            return 0
        if (
            self.chip_smbus
            and self.smbus_base is not None
            and 0 <= (off := port - self.smbus_base) < 16
            and (value := self._chip_smbus_read(off)) is not None
        ):
            return value
        if self.aladdin and (acpi_off := self._m7101_acpi_offset(port, size)) is not None:
            return int.from_bytes(self.m7101_acpi[acpi_off : acpi_off + size], "little")
        # PCI configuration mechanism #2 (Intel 430LX/NX "Neptune" boards): CF8h as a byte is
        # the enable register (key in bits 4-7, function), CFAh the forward register (bus);
        # with a key set, ports C000h-CFFFh reach the configuration spaces
        if port == 0xCF8 and size == 1:
            return self.pci_cse
        if port == 0xCF9 and size == 1:
            return self.reset_control
        if port == 0xCFA and size == 1:
            return self.pci_forward
        if 0xC000 <= port <= 0xCFFF and self.pci_cse & 0xF0:
            saved, self.pci_addr = self.pci_addr, self._mech2_address(port)
            try:
                return self._in(uc, 0xCFC + (port & 3), size, _user)
            finally:
                self.pci_addr = saved
        if port == 0x3F4:  # main status: ready; with results waiting, data to the CPU, busy;
            if not self.fdc_dor & 4 or self.fdc_waking:  # held in reset (DOR bit 2 clear,
                # as after power-on) and a moment after: not ready (PCChips M571 halts when a
                # controller is ready right after the reset; others poll until it is)
                self.fdc_waking = max(0, self.fdc_waking - 1)
                return 0x00
            return 0xD0 if self.fdc_results else 0x80
        if port == 0x3F5:
            return self.fdc_results.pop(0) if self.fdc_results else 0
        if port == 0x3F7:  # digital input: no disk change
            return 0
        if port == 0xB2 and self.smm:  # (the command, for the SMM handler)
            return self.apm_command
        if port == 0xB3 and size == 1:  # APM status: a scratch byte, 0 after power-on (an
            return self.apm_status  # AMIBIOS boot block resets while it reads non-zero, rc6103)
        if self.ite_monitor and 5 <= port - self.ite_monitor <= 6:
            port = 0x290 + port - self.ite_monitor  # (the monitor at the ITE's own base)
        if port == 0x295 and size == 1:  # Winbond hardware monitor's index: read back, not
            return self.hwmon_index & 0x7F  # busy (bit 7; AMIBIOS 7 waits for it, s85mir3l)
        if port == 0x296 and size == 1:
            index = self.hwmon_index & 0x7F
            if self.hwmon_winbond is None and self.hwmon_started and 0x27 <= index <= 0x2A:
                # started with 40h = 01h and read at Winbond's temperature and fans before
                # any register only ITE has (PCChips 747; M586LMR selects ITE's 13h first)
                self.hwmon_winbond = True
            layout = HWMON_WINBOND if self.hwmon_winbond else HWMON_ITE
            value = HWMON_VOLTAGES.get(index, layout.get(index))
            if self.hwmon_winbond and self.hwmon_bank in (1, 2) and index in (0x50, 0x51):
                value = 0x20 if index == 0x50 else 0x00  # temperatures 2 and 3: 32.0 C
            elif self.hwmon_winbond and self.hwmon_bank == 5:
                value = HWMON_WINBOND_BANK5.get(index, value)
            if value is not None:
                return value
            if index in self.hwmon_divisors:
                return self.hwmon_divisors[index]
            if (count := self._fan_count(index)) is not None:
                return count
        if size == 1 and (reg := self._via_hwmon_index(port)) is not None:
            if reg in (0x29, 0x2A):
                shift = self.via_hwmon[0x47] >> 2 * (reg - 0x27) & 3
                return min(0xFE, max(1, round(1_350_000 / (FAN_RPM[reg - 0x29] << shift))))
            return self.via_hwmon[reg]
        if port == 0x800 and self.mylex_counter:  # (MVE486: the memory test's byte count,
            return uc.reg_read(UC_X86_REG_EBX) >> 16 & 0xFF  # compared with its own in EBX)
        if port == 0x2A and self.um8498_phase == 2:
            return self.um8498_regs[self.um8498_index]
        if port == 0x23 and self.cpu_cyrix and self.ali_index == 0xFE:
            return 0x1B  # DIR0, the processor's own ID: a Cx486DX2 (18dstn2a looks it up)
        if port == 0x23 and self.key_regs is not None:
            return self.key_regs[self.ali_index]
        if port == 0x23 and self.scat:
            if self.ali_index > 0x4F and self.ali_index != 1:
                return 0xFF
            return self.scat_regs[self.ali_index] & (0x3F if self.ali_index == 0x45 else 0xFF)
        if self.ali and port in (0xF4, 0xF8, 0xFC) and self.ali_ide[0xF4] == 0x30:
            return self.ali_ide.get(port, self.ali_ide_regs[self.ali_ide[0xF8]])
        if port == 0x23 and (self.ali_unlocked or self.sis471 or self.m6117_unlocked or self.stpc):
            return self.ali_regs[self.ali_index]  # (SiS 85C471: read back as written)
        if port == 0x26 and size == 2 and self.vesuvius is not None:
            return self.vesuvius.get(self.vesuvius_index, 0)
        if port == 0x24 and self.opti_wrote:
            index = self.ali_index
            return self.opti_regs[index] if index < 0x12 or index >= 0x20 else 0xFF
        if port == 0xA9 and self.via_wrote:
            return self.via_regs[self.via_index]
        if port == 0x63:  # (PC Partner H8010's AMI setup waits for a high, then a low)
            self.port63 ^= 0x10
            return self.port63
        if port == 0x62 and self.xt_ppi:
            # an XT's 8255 port C: switch block 1, its high half with port 61h bit 3 set (no
            # POST loop, all memory banks; CGA 80 columns, one floppy), timer 2's output in
            # bit 5, no parity or I/O channel errors in bits 6-7 (read as FFh, Emerson's
            # Phoenix XT BIOS 1.13 took them for a parity error and restarted POST for ever)
            switches = XT_SWITCHES >> 4 if self.port61 & 8 else XT_SWITCHES & 0x0F
            return switches | self.port61 & 0x20
        if port == 0x240 and self.xt_ppi:  # (an XT's CMOS data port: see _out)
            return self._in(uc, 0x71, size, _user)
        if port == 0x82D:  # (bit 0 clear: Tyan i845 POST sets its clock and resets for ever)
            return 1
        if port == 0x70 and size == 1:
            return self.cmos_index_written
        if port == 0x71 and self._rtc_upper_bank():
            return self.cmos_hi[self.cmos_index & 0x7F]
        if port == 0x71:
            if (bank := self._sis_rtc_bank()) is not None:
                return bank[self.cmos_index & 0x7F]
            if self.cmos_index == 0x0C:  # interrupt flags, cleared by reading
                # the periodic flag (PF) and update-ended flag (UF) are set by time whether
                # their interrupts are on or not: a program polling them sees them come
                # (Quadtel's setup waits for PF between two looks at its clock)
                self.rtc_flag_reads += 1
                if self._rtc_period_over():
                    self.rtc_flags |= 0x40
                if self.rtc_flag_reads % 64 == 0 and not self.cmos[0x0B] & 0x80:
                    self.rtc_flags |= 0x10
                flags, self.rtc_flags = self.rtc_flags, 0
                return flags
            if self.cmos_index & 0x7F == 0x0A:
                # update in progress (bit 7) for a moment each second while the clock runs:
                # POST checks that it comes (Phoenix 1.10 waits for it, else "RTC error")
                self.rtc_a_reads += 1
                value = self.cmos[0x0A] & 0x7F
                if (
                    self.rtc_a_reads % 64 == 0
                    and value & 0x70 == 0x20
                    and not self.cmos[0x0B] & 0x80
                ):
                    value |= 0x80
                return value
            if self.cmos_index == 0x00:  # the clock runs: seconds advance as they are read
                return self._rtc_seconds()
            index = self.cmos_index & 0x7F
            if index == 0x0D and self.rtc_valid is not None:
                valid, self.rtc_valid = self.rtc_valid, 0x80
                return valid
            if index >= 0x0E:  # (no clock register: only a program changes it)
                if index != self.cmos_polled:
                    self.cmos_polled, self.cmos_polls = index, 0
                self.cmos_polls += 1
                if self.cmos_polls > CMOS_POLLS:
                    self.stopped_reason = f"polling CMOS register {index:02X}h"
                    uc.emu_stop()
            return self.cmos[index]
        if port in (0x73, 0x75):
            return self.cmos_hi[self.cmos_hi_index]
        pm = self._pm_offset(port)
        if pm is not None:
            if self.via_pm_base and 0xE0 <= pm < 0xF0 and size == 1:
                return self._via_smbus(pm)
            if self.via_pm_base and pm == 0xE6 and size == 2:  # a word's data (k7asa's fans)
                return self._via_smbus(0xE6) | self.via_smb[7] << 8
            if 0x08 <= pm < 0x0C:  # PM timer, 3.58 MHz: time passes as it is read
                self.pm_timer = (self.pm_timer + 0x40) & 0xFFFFFF
                return self.pm_timer >> 8 * (pm - 8) & ((1 << 8 * size) - 1)
            if 0x30 <= pm < 0x34 and self.io_bases["pm"][1] == 0x40 and self._piix4_pm():
                gpi = self.piix4_gpi.to_bytes(4, "little")[pm - 0x30 :]  # (read-only inputs)
                return int.from_bytes(gpi[:size].ljust(size, bytes(1)), "little")
            if self.sis_phoenix and 0x64 <= pm < 0x66:
                # SiS 96x: the levels of the GPIO pins; those selected as inputs (68h-69h) are
                # high (Fujitsu Siemens D1875: pin 13 low is the recovery jumper)
                return int.from_bytes(self.pm_regs[pm + 4 : pm + 4 + size], "little")
            if self.sis_phoenix and pm == 0x61:
                # what switched the machine on: the power button (bit 15 of 60h-61h). Without a
                # cause it was the mains coming back, and the D1875 goes off again
                return 0x80
            regs = bytearray(self.pm_regs[pm : pm + size]).ljust(size, bytes(1))
            host = self.pci_devices.get((0, 0), b"")
            if host[2:4] == b"\x30\x25" and pm <= 0x2D < pm + size:
                # 850 boards: GPE1_STS bit 8, GPIO 8 is low (Gigabyte GA-8TM's boot block takes
                # a high pin, which GPI_INV does not invert, for the recovery jumper; the
                # GA-6CXB7, an 820 board, takes a low one)
                regs[0x2D - pm] |= 0x01
            if pm <= 0x1D < pm + size and self.io_bases["pm"] == self._sis_pm_space():
                regs[0x1D - pm] = regs[0x1D - pm] & 0x0F | self.sis_gpi_inputs
            south = self.pci_devices.get((17, 0), b"")
            if 0x48 <= pm < 0x4C and bytes(south[0:4]) in VT823X:
                # the VT8233's and its successors' GPI pins, unconnected ones pulled high (low,
                # one is 3388-1's jumper for "Manufacturing Mode", with no way into the setup)
                regs[:] = b"\xff" * size
            return int.from_bytes(regs, "little")
        if port in (0x3C5, 0x3CF):
            regs, which = (self.vga_seq, 0) if port == 0x3C5 else (self.vga_gc, 1)
            return regs[self.vga_index[which]]
        ac97 = self.pci_devices.get((31, 5))
        if (
            ac97 is not None
            and port & ~1 == (int.from_bytes(bytes(ac97[0x14:0x16]), "little") & 0xFFC0) + 0x34
        ):
            return 0  # AC'97 codec access semaphore: free (no codec answers behind it)
        if port == 0xCF8 and size == 4:  # PCI configuration address: reads back (mechanism #1)
            return self.pci_addr
        if 0xCFC <= port <= 0xCFF and (self.pci_addr & 0x80FFFF00) == 0x80000000:
            reg = (self.pci_addr & 0xFC) + (port - 0xCFC)
            base = self.pam_base
            if base <= reg and reg + size - 1 <= base + 6 and self.pam_valid:  # PAM read back (also
                # when the host bridge itself is not recognised in the ROM)
                return int.from_bytes(bytes(self.pam[reg - base : reg - base + size]), "little")
        if 0xCFC <= port <= 0xCFF and (cfg := self._pci_config()) is not None:
            reg = (self.pci_addr & 0xFC) + (port - 0xCFC)
            return int.from_bytes(bytes(cfg[reg : reg + size]).ljust(size, b"\xff"), "little")
        if port == 0x64 and self.kbc_ibf:
            self.kbc_ibf = False
            return 0x1A | (self.kbc_command_byte & 4)
        if port == 0x64 and self.kbc_busy:  # still testing itself: nothing to read yet
            self.kbc_busy -= 1
            return 0x18 | (self.kbc_command_byte & 4)
        if port == 0x60 and self.kbc_busy:  # read too early: the byte from before
            return self.kbc_last
        if port == 0x64 and self.kbc_gap:
            self.kbc_gap -= 1
            return 0x18 | (self.kbc_command_byte & 4)
        if port == 0x64:  # input buffer empty, keyboard enabled; bit 0: a reply is waiting;
            # bit 2: system flag from the command byte (0 after power-on = cold boot)
            aux = 0x20 if self.kbc_queue and self.kbc_aux else 0  # bit 5: byte from the mouse
            if (
                self.kbc_queue
                and not self.kbc_aux
                and self.irq_hook is None
                and self.kbc_command_byte & 0x01
                and not self.pic_mask & 0x02
                and self.kbc_reads != self.irq_read_mark
            ):
                # a byte left in the output buffer raises IRQ 1 also when no keys are being
                # typed (PCChips M571LMR: POST waits with STI for the handler to take it)
                self._want_hook("irq_hook")
            return 0x18 | aux | (self.kbc_command_byte & 4) | (1 if self.kbc_queue else 0)
        if port == 0x60 and self.kbc_queue:
            self.kbc_reads += 1
            value = self.kbc_last = self.kbc_queue.pop(0)
            self.key_gap = 100  # the keyboard sends its next byte a moment later
            # (keyboard replies only: Phoenix 4.0 reads the mouse's reset reply at once, HN440)
            self.kbc_gap = 2 if self.kbc_queue and not self.kbc_aux else 0
            self.kbc_aux = self.kbc_aux and bool(self.kbc_queue)
            return value
        if port == 0x60:  # read again: the output buffer still holds the last byte
            return self.kbc_last
        if port == 0x94 and self.flash_half:
            return self.port94
        if self.logic_chip and port == 0xF1:
            return 0xFE | (self.multiplier_set == 2)
        if port == 0xE0 and self.e0_latch is not None:
            return self.e0_latch
        if port == 0x92:
            value = self.port92_bit0 | (2 if self.a20_fast else 0)
            if self.port92_clocked:
                self.port92_reads += 1
                value |= (self.port92_reads >> 4 & 1) << 7
            return value
        if self.smbus_base is not None and 0 <= port - self.smbus_base < 16:
            if port == self.smbus_base and self.smbus_busy:  # the transaction is seen running
                self.smbus_busy -= 1  # once (Supermicro S2DG2 waits for busy, then for idle)
                return self.smbus[0] | 0x01
            if (
                port == self.smbus_base
                and self.smbus_block_left >= 0
                and self.smbus[0] & 0x80
                and not self.smbus_block_read
            ):
                # a BYTE_DONE of a block write after its last byte (the model counts one more,
                # see _smbus_write) awaited by nobody: polled for INTR instead (Intel D845WR's AMI
                # writes its clock generator so), the transaction ends
                self.smbus_block_polls += 1
                if self.smbus_block_polls > 64:
                    self.smbus[0] = self.smbus[0] & ~0x80 | 0x02
                    self.smbus_block_left, self.smbus_block_polls = -1, 0
            if port == self.smbus_base and self.smbus_result and not self.smbus[0] & 0x1E:
                # the end of the last transaction cleared at once (the emulated one ends with
                # its start) and still awaited: it comes again after a while (PCChips M902LU
                # clears with FFh right after the start, then waits for an end bit)
                self.smbus_idle += 1
                if self.smbus_idle > 64:
                    self.smbus[0] |= self.smbus_result
                    self.smbus_result = 0
            if port - self.smbus_base == 2:  # control: START (bit 6) is write-only, reads 0
                self.smbus_buffer_at = 0  # (w1641v11's AMI waits for it to clear)
                return self.smbus[2] & ~0x40
            if port - self.smbus_base == 7 and self.smbus[0x0D] & 0x02 and self.smbus_buffer:
                at = self.smbus_buffer_at
                self.smbus_buffer_at = (at + 1) % 32
                return self.smbus_buffer[at] if at < len(self.smbus_buffer) else 0
            return self.smbus[port - self.smbus_base]
        if self.dma_high is not None and port in ESC_DMA_COUNTS:
            return self.dma_high.get(ESC_DMA_COUNTS[port], 0)
        if 0x481 <= port <= 0x48F or (
            self.dma_pages_ext and (0x401 <= port <= 0x40F or 0x4C1 <= port <= 0x4CF)
        ):
            return self.dma_pages[port & 0x0F]
        if 0x80 <= port <= 0x8F:  # (a word reaches two of them, low first: Mylex MVI486's
            if size == 2 and port < 0x8F:  # "word splitter / byte shifter" test)
                return self.dma_pages[port - 0x80] | self.dma_pages[port - 0x7F] << 8
            return self.dma_pages[port - 0x80]
        if port in (0x21, 0xA1):  # PIC interrupt masks read back
            return self.pic_mask if port == 0x21 else self.pic2_mask
        if port == 0x20 and self.pic_ocw3 is not None:
            # the register OCW3 chose: in service (IRQ 0 and 1 delivered and not ended) or
            # requested (AMI's 1987-88 POST checks both inside nested timer and keyboard
            # interrupts: "INTERRUPT CONTROLLER #1 ERROR" without them)
            # The emulated timer ticks whenever a slice ends, also where the board's would not
            # yet (Mecer B639's Quadtel POST: a tick at its unexpected-interrupt handler, which
            # reads ISR and masks the IRQ it finds - then POST went on without a timer and
            # booted): IRQ 0 shows only nested inside IRQ 1's handler, as that test needs it
            if self.pic_ocw3:
                return int(self.irq0_nested) | int(self.irq1_in_service) << 1
            # (a byte waiting in the 8042 is requested before the keyboard hook raises it)
            waiting = bool(self.kbc_queue) and not self.kbc_aux and self.kbc_command_byte & 1
            return int(bool(self.irq_pending or waiting)) << 1
        if port in (0x20, 0xA0):  # no interrupt requested or in service
            return 0
        if self._dma_register(port) is not None and size == 1:
            return self._dma_access(port, None)
        if self._dma_register(port) is not None and size == 2 and port < 0x07:
            # a word read is two byte reads on the ISA bus (ASUS SP-AX reads "PM status" at
            # port 0 while its base address is still 0, and halts if bit 8 is set)
            return self._dma_access(port, None) | self._dma_access(port + 1, None) << 8
        if port in (0x3B5, 0x3D5):  # CRTC registers read back
            index, regs = self.crtc[port - 1]
            return regs[index & 0x1F]
        if port in (0x3B4, 0x3D4):
            return self.crtc[port][0]
        if (base := self._ich_gpio_base()) and 0 <= (off := port - base) < 0x40:
            n = min(size, 0x40 - off)
            data = bytes(self._ich_gpio_byte(off + i) for i in range(n)) + b"\xff" * (size - n)
            return int.from_bytes(data, "little")
        if (base := self._via_pm_base()) and 0x48 <= port - base < 0x4C:
            return int.from_bytes(VIA_GPI[port - base - 0x48 :][:size], "little")
        if port == 0xF3 and self.acc_regs is not None:
            return self.acc_regs[self.acc_index]
        if port == 0x1EF:  # (Award 3.03 on an HT101/102 board stops at POST code 03 on FFh)
            return self.headland[self.headland_index]
        if port == 0x863:  # (AMIBIOS 7 on SiS 645/650: goes on when 0F0h of it is clear)
            return 0
        if port == 0x860:  # SiS 961/962 ACPI (base 800h) + 60h: AMI Hi-Flex on SiS K7 boards
            return 0  # sets bit 0 at 862h and waits for this to read 0 (PCChips M841, Matsonic
            # MS8318E, run as the VIA model since a VIA ID is in their ROMs)
        if (
            port & 0x7F == 0x60
            and (lpc := self.pci_devices.get((1, 0))) is not None
            and self.pci_devices.get((0, 0), b"")[2:4] == b"\x30\x07"
            and port - 0x60 == int.from_bytes(bytes(lpc[0x74:0x76]), "little") & ~0x7F
        ):
            return 0  # the same on the SiS 730, its ACPI base in device 1's 74h (810-bios)
        # display enable / vertical retrace toggle as the screen is drawn (3BAh in monochrome
        # modes: pci450-a's video BIOS waits for it there)
        if port in (0x3DA, 0x3BA):
            self.vga_status ^= 0x09
            return self.vga_status
        if port in (0x2F, 0x4F) and size == 1:
            return self.sio_regs.get(self._sio_key(port - 1), 0xFF)
        if port == 0x3F1 and size == 1 and self.ali_sio_open:
            key = self._sio_key(0x3F0)
            return self.sio_regs.get(key, 0x04 if key[2] == 0x74 else 0x00)
        if port in (0x2E, 0x4E) and size == 1 and self.sio_index[port]:
            return self.sio_index[port]  # (it echoes what was written: Dell's POST compares)
        return (1 << 8 * size) - 1  # nothing there: all bits set (a PCI slot without a device)

    def _ali_sio_write(self, port: int, value: int) -> bool:
        """ALi's or SMSC's Super I/O configuration at 3F0h (index) and 3F1h (data): True if
        taken."""
        if not self.ali_sio_open:
            if port == 0x3F0:  # (ali_sio_key: the byte before was 51h)
                self.ali_sio_open = bool(self.ali_sio_key) and value == 0x23
                self.sio_3f0_close = 0xBB
                if not self.ali_sio_open and value == 0x55:
                    self.ali_sio_open, self.sio_3f0_close = True, 0xAA
                self.ali_sio_key = int(value == 0x51)
            return False
        if port == 0x3F0:
            if value == self.sio_3f0_close:
                self.ali_sio_open = False
            else:
                self.sio_index[0x3F0] = value
            return True
        self.sio_regs[self._sio_key(0x3F0)] = value
        return True

    def _rtc_upper_bank(self) -> bool:
        """SMSC's Super I/O with a clock in it: register F0h of logical device 6, bit 7, puts
        the upper 128 bytes of the CMOS RAM behind ports 70h/71h (686LCD-S). With bit 4 set as
        well the clock's own bank stays there and the other one goes to a port pair of its own
        (registers 62h/63h; Dell's Dimensions of 1997: F0h at 7Ch) - as in 86Box's model."""
        return self.sio_regs.get((0x3F0, 6, 0xF0), 0) & 0x90 == 0x80

    def _sio_key(self, port: int) -> tuple:
        """The Super I/O register the index port points at: global registers below 30h,
        logical device registers (the device in register 07h) from 30h on."""
        index = self.sio_index[port]
        if index < 0x30:
            return port, None, index
        return port, self.sio_regs.get((port, None, 0x07), 0), index

    def _e000_rom(self, value: int) -> None:
        """Register 11h through ECh/EDh (the chipset of the 1998 Award 3.20 images fts...d824
        and fts...d4hvl: AAh, then a far jump into E000 to go on there while it copies
        E000 to F000): two bits for each 16 KB of E0000-EFFFF, 10b shows the ROM's top
        64 KB, the BIOS's own segment, there as well. Where POST has copied E0000 onto itself
        (01b: ROM read, RAM written), 10b shows that copy."""
        if self.e000_copy:
            return
        blocks = [block for block in range(4) if value >> 2 * block & 3 == 2]
        if not blocks:  # (other boards' 11h: F5h, F0h - jet-fm27c512)
            return
        top = bytes(self.uc.mem_read(0x100000000 - 0x10000, 0x10000))
        for block in blocks:
            part = top[block * 0x4000 : (block + 1) * 0x4000]
            self.uc.mem_write(0xE0000 + block * 0x4000, part)
        _flush_tb(self.uc)

    def _ite_monitor_base(self, config: int) -> None:
        """The base of an ITE environment controller (logical device 4: 60h-61h, on with 30h
        bit 0) as set through the config port: its address and data ports (base + 5 and 6) are
        the monitor's, as 295h/296h. Only bases from 400h on (PCChips' ITE boards: 800h; a
        serial port is logical device 4 of other Super I/O chips). A Winbond's hardware monitor
        is its logical device 0Bh the same way (s147r13: 530h), in Winbond's layout."""
        regs = self.sio_regs
        self.ite_monitor = 0
        for ldn in (4, 0x0B):
            base = regs.get((config, ldn, 0x60), 0) << 8 | regs.get((config, ldn, 0x61), 0)
            if regs.get((config, ldn, 0x30), 0) & 1 and base >= 0x400:
                self.ite_monitor = base & 0xFFF8
                if ldn == 0x0B and self.hwmon_winbond is None:
                    self.hwmon_winbond = True
                return

    def _div_overflow(self, uc: Uc) -> bool:
        """A 32-bit DIV whose quotient does not fit: BIOSes measure the CPU clock with RDTSC
        over a delay and divide by the expected count (PCChips M571); Unicorn's time stamp
        counter follows the host clock, so the quotient overflows. The division is done
        again with EDX cleared (the clock it shows is then wrong, nothing else). 16-bit and
        8-bit DIVs the same way (Fujitsu-Siemens D1185's Phoenix works out and prints its CPU
        clock with them, also behind a segment prefix: DX and the upper half of EAX cleared,
        which its "cdq" fills from, or AH). A division by zero gives quotient 0 and is skipped
        (a loop that divides until the quotient is 0 then ends)."""
        try:
            pc = self._code_address()
            code = bytes(uc.mem_read(pc, 16))
        except UcError:
            return False
        i, wide = 0, False
        while i < 4 and code[i] in (0x26, 0x2E, 0x36, 0x3E, 0x64, 0x65, 0x66, 0x67):
            wide = wide or code[i] == 0x66
            i += 1
        if code[i] not in (0xF6, 0xF7) or code[i + 1] >> 3 & 7 != 6:
            return False
        eax, edx = uc.reg_read(UC_X86_REG_EAX), uc.reg_read(UC_X86_REG_EDX)
        if code[i] == 0xF6 and eax & 0xFF00:
            uc.reg_write(UC_X86_REG_AH, 0)
            return True
        if code[i] == 0xF7 and wide and edx:
            uc.reg_write(UC_X86_REG_EDX, 0)
            return True
        if code[i] == 0xF7 and not wide and (edx & 0xFFFF or eax >> 16):
            uc.reg_write(UC_X86_REG_EDX, edx & 0xFFFF0000)
            uc.reg_write(UC_X86_REG_EAX, eax & 0xFFFF)
            return True
        insn = next(self.disasm.disasm(code, 0), None)  # the divisor is 0
        if insn is None:
            return False
        uc.reg_write(
            UC_X86_REG_EAX,
            eax
            & (
                0xFFFF0000 if code[i] == 0xF7 and not wide else 0xFFFF0000 if code[i] == 0xF6 else 0
            ),
        )
        if code[i] == 0xF7:
            uc.reg_write(UC_X86_REG_EDX, 0 if wide else edx & 0xFFFF0000)
        uc.reg_write(UC_X86_REG_EIP, uc.reg_read(UC_X86_REG_EIP) + insn.size)
        return True

    def _div_guard_hook(self, uc: Uc, address: int, size: int, _user: object) -> None:
        """Before a DIV that has faulted once: if its quotient would not fit, the upper part
        of the dividend is cleared first (as _div_overflow does after a fault)."""
        if uc.reg_read(UC_X86_REG_CR0) & 1:
            return
        try:
            insn = next(self.disasm_detail.disasm(bytes(uc.mem_read(address, 16)), 0), None)
        except UcError:
            return
        if insn is None or insn.mnemonic != "div" or not insn.operands:
            return
        op, x86 = insn.operands[0], capstone.x86

        def reg(r: int) -> int:
            return uc.reg_read(getattr(x86_const, "UC_X86_REG_" + insn.reg_name(r).upper()))

        if op.type == x86.X86_OP_REG:
            divisor = reg(op.reg)
        elif op.type == x86.X86_OP_MEM:
            m, off = op.mem, op.mem.disp
            if m.base:
                off += reg(m.base)
            if m.index:
                off += reg(m.index) * m.scale
            if 0x67 not in insn.prefix:
                off &= 0xFFFF
            seg = m.segment or (
                x86.X86_REG_SS
                if insn.reg_name(m.base) in ("bp", "sp", "ebp", "esp")
                else x86.X86_REG_DS
            )
            try:
                divisor = int.from_bytes(uc.mem_read((reg(seg) << 4) + off, op.size), "little")
            except UcError:
                return
        else:
            return
        if not divisor:
            return  # (the fault path skips it)
        eax, edx = uc.reg_read(UC_X86_REG_EAX), uc.reg_read(UC_X86_REG_EDX)
        if op.size == 1 and (eax & 0xFFFF) // divisor > 0xFF:
            uc.reg_write(UC_X86_REG_AH, 0)
        elif op.size == 2 and ((edx & 0xFFFF) << 16 | eax & 0xFFFF) // divisor > 0xFFFF:
            uc.reg_write(UC_X86_REG_EDX, edx & 0xFFFF0000)
            uc.reg_write(UC_X86_REG_EAX, eax & 0xFFFF)
        elif op.size == 4 and (edx << 32 | eax) // divisor > 0xFFFFFFFF:
            uc.reg_write(UC_X86_REG_EDX, 0)

    def _fan_count(self, index: int) -> int | None:
        """A turning fan's count at hardware-monitor register index (None: not a fan's)."""
        div = self.hwmon_divisors
        if self.hwmon_winbond and 0x28 <= index <= 0x2A:
            fan = index - 0x28
            low = (div[0x47] >> 4 + 2 * fan if fan < 2 else div[0x4B] >> 6) & 3
            shift = low | (div[0x5D] >> 5 + fan & 1) << 2
        elif not self.hwmon_winbond and 0x0D <= index <= 0x0F:
            fan = index - 0x0D
            shift = div[0x0B] >> 3 * fan & 7 if fan < 2 else 3 if div[0x0B] & 0x40 else 1
        else:
            return None
        return min(0xFE, max(1, round(1_350_000 / (FAN_RPM[fan] << shift))))

    def _smbus_winbond(self, reg: int, regs: bytes | bytearray) -> int:
        """A Winbond monitor's register on the SMBus at 2Ch or 2Dh, from 20h on (at 2Dh beside
        the GL520SM's below; each BIOS reads its own): what the 295h model answers in Winbond's
        layout, the vendor ID in 4Fh by the bank select 4Eh (bit 7: high byte 5Ch, else A3h)."""
        if reg == 0x4F:
            return 0x5C if regs[0x4E] & 0x80 else 0xA3
        value = HWMON_VOLTAGES.get(reg, HWMON_WINBOND.get(reg, self.hwmon_divisors.get(reg)))
        if value is None:
            saved, self.hwmon_winbond = self.hwmon_winbond, True
            value = self._fan_count(reg)
            self.hwmon_winbond = saved
        return regs[reg] if value is None else value

    def _cpuid(self, uc: Uc, _user: object) -> int:
        """The processor's name (CPUID 80000002h-80000004h) and extended features (80000001h)
        as on the board's own CPUs, and the signature (CPUID 1) a driver chose (reset_edx); the
        emulated CPU answers everything else."""
        leaf = uc.reg_read(UC_X86_REG_EAX) & 0xFFFFFFFF
        if self.cpu_cyrix and leaf in (0, 1):
            for reg, value in zip(
                (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_EDX, UC_X86_REG_ECX),
                (
                    (1, *struct.unpack("<3I", b"CyrixInstead"))
                    if leaf == 0
                    else (self._reset_signature(), 0, 0x00000001, 0)
                ),
            ):
                uc.reg_write(reg, value)
            return 1
        if leaf == 1 and self.reset_edx is not None:
            family = self.reset_edx >> 8 & 0x0F
            # (features of that time: FPU ... CMOV and MMX from the Pentium II on, the
            # Pentium's base set, a 486's FPU; an Athlon's)
            features = (
                0x0183F9FF
                if self.cpu_amd
                else 0x0080FBFF if family >= 6 else 0x000001BF if family == 5 else 0x00000001
            )
            for reg, value in zip(
                (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX),
                (self.reset_edx, 0, 0, features),
            ):
                uc.reg_write(reg, value)
            return 1
        if (
            leaf >= 0x80000000
            and self.reset_edx is not None
            and not self.cpu_amd
            and self.reset_edx >> 8 & 0x0F <= 6
        ):
            # an Intel processor up to the Pentium III has no extended leaves, so no brand
            # string: the BIOS names it from its own table (not Unicorn's "Intel Core
            # Processor")
            for reg in (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX):
                uc.reg_write(reg, 0)
            return 1
        if leaf == 0x80000000 and not self.cpu_amd and not self.cpu_cyrix:
            # an Intel processor answers with the highest leaf alone, the other registers 0
            # (AMD's with its vendor, as Unicorn does): AMIBIOS 7 on the SiS 645 stores through
            # the BX it had before, which then wrote into its runtime code
            for reg, value in zip(
                (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX),
                (0x80000008 if self.cpu_brand is None else 0x80000004, 0, 0, 0),
            ):
                uc.reg_write(reg, value)
            return 1
        if self.cpu_brand is None:
            return 0
        if self.cpu_p4_signature and leaf == 2 and not self.cpu_amd:
            eax, edx = self.pentium_4.caches
            for reg, value in zip(
                (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX),
                (eax, 0, 0, edx),
            ):
                uc.reg_write(reg, value)
            return 1
        if self.cpu_p4_signature and leaf == 1 and not self.cpu_amd:
            for reg, value in zip(
                (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX),
                (self.pentium_4.signature, self.pentium_4.brand, 0, 0xBFEBFBFF),
            ):
                uc.reg_write(reg, value)
            return 1
        if self.cpu_amd and leaf in (0, 1):  # vendor; an Athlon (family 6, model 4)
            values = (
                (1, *struct.unpack("<3I", b"AuthenticAMD"))
                if leaf == 0
                else (0x642, 0, 0, 0x0183F9FF)
            )
            for reg, value in zip(
                (
                    (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_EDX, UC_X86_REG_ECX)
                    if leaf == 0
                    else (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX)
                ),
                values,
            ):
                uc.reg_write(reg, value)
            return 1
        if leaf == 0x80000001:  # no extended features (a Pentium 4 of those years: no 64-bit)
            for reg in (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX):
                uc.reg_write(reg, 0)
            return 1
        if not 0x80000002 <= leaf <= 0x80000004:
            return 0
        assert self.cpu_brand is not None
        part = (
            self.cpu_brand.rjust(47).encode().ljust(48, bytes(1))[16 * (leaf - 0x80000002) :][:16]
        )
        for reg, value in zip(
            (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX),
            struct.unpack("<4I", part),
        ):
            uc.reg_write(reg, value)
        return 1

    def _patch_msr_reads(self) -> bool:
        """ "mov ecx,2Ah / rdmsr" (EBL_CR_POWERON) becomes "mov eax, <ratio in bits 22-26> /
        cdq", as long: a P6-style CPU at 15 times its bus clock. In conventional memory (where
        modules are unpacked) from the start; in the ROM only once POST is past its first steps,
        where a boot block checksums itself (Zida LX98, which resets until the ratio it reads
        is the one it wants). Never in the last 8 KB below 1 MB: Zida's ZX98 and BXi98 boot
        blocks checksum F000:E000-FFFF again later and hang on a patched copy."""
        top = 0x100000 if len(self.post_codes_seen) >= 3 else 0xA0000
        memory = bytes(self.uc.mem_read(0, top))
        at = memory.find(RDMSR_RATIO)
        patched = False
        while 0 <= at < self.msr_patch_end:
            self.uc.mem_write(at, RDMSR_RATIO_PATCH)
            patched = True
            at = memory.find(RDMSR_RATIO, at + 1)
        if self.cpu_p4_signature and not self.cpu_amd:
            clock = b"\x66\xb8" + self.pentium_4.clock.to_bytes(4, "little") + b"\x66\x99"
            at = memory.find(RDMSR_P4)
            while 0 <= at < self.msr_patch_end:
                if not memory.startswith(P4_RATIO_CMP, at):  # (patched below)
                    self.uc.mem_write(at, clock)
                    patched = True
                at = memory.find(RDMSR_P4, at + 1)
            at = memory.find(RDMSR_P4_RATIO)
            while 0 <= at < self.msr_patch_end:
                self.uc.mem_write(at, RDMSR_P4_RATIO_PATCH)
                patched = True
                at = memory.find(RDMSR_P4_RATIO, at + 1)
        top_mem = b"\x66\xb8" + self.ram_top.to_bytes(4, "little") + b"\x66\x99"
        for pattern, offset, replacement, end in (
            (P4_RATIO_CMP, 12, b"\x38\xc0", self.msr_patch_end),
            (P4_RATIO_FIXED, 13, b"\xeb", self.msr_patch_end),
            (SMI_FLAG_WAIT, 6, b"\x90\x90", self.msr_patch_end),
            (RAM_TEST, 0, RAM_TEST_PATCH, self.msr_patch_end),
            (RDMSR_TOP_MEM, 0, top_mem, 0x100000),  # (in the boot block itself)
        ) + (((CPUID_TEST, 10, b"\xeb", self.msr_patch_end),) if self.stpc else ()):
            at = memory.find(pattern)
            while 0 <= at < end:
                self.uc.mem_write(at + offset, replacement)
                patched = True
                at = memory.find(pattern, at + 1)
        if patched:
            _flush_tb(self.uc)
        return patched

    def _pass_rom_sum(self) -> None:
        """ROM_SUM_CHECK in the boot block's copy in conventional memory: made to pass (the
        ROM itself is left as it is, later checks of it see it unchanged)."""
        memory = bytes(self.uc.mem_read(0, 0xA0000))
        for m in ROM_SUM_CHECK.finditer(memory):
            self.uc.mem_write(m.end() - 2, b"\x33")  # xor eax,eax
        _flush_tb(self.uc)

    def _phoenix_cpu_search(self) -> None:
        """PHOENIX_CPU_SEARCH below 1 MB: its fallback takes the table's first entry."""
        memory = bytes(self.uc.mem_read(0, 0x100000))
        patched = False
        for m in PHOENIX_CPU_SEARCH.finditer(memory):
            self.uc.mem_write(m.end() - 5, b"\xbe" + m.group(1) + b"\x90\x90")
            patched = True
        if patched:
            _flush_tb(self.uc)

    def _end_delay_loop(self, uc: Uc) -> None:
        """A loop of nothing but a delay port write (out to it, jmp $+2s, loop back: Gigabyte
        GA-6VXD7's AMI waits 4096 of them, again and again) ends after this pass: CX = 1.
        The same for "rep outsb" there (NEC Ready 325's delay of 10 to 94 bytes: 4 million
        writes in a POST), with SI where it would end. In protected mode only a Dell's (the SMI
        handler of the Dimension 5000)."""
        if uc.reg_read(UC_X86_REG_CR0) & 1 and not self.delay_84:
            return
        code = bytes(uc.mem_read(self._code_address(), 12))
        if code[:2] == b"\xf3\x6e":
            left = uc.reg_read(UC_X86_REG_CX) - 1
            if left > 0:
                step = -left if uc.reg_read(UC_X86_REG_EFLAGS) & 0x400 else left
                uc.reg_write(UC_X86_REG_SI, uc.reg_read(UC_X86_REG_SI) + step & 0xFFFF)
                uc.reg_write(UC_X86_REG_CX, 1)
            return
        loop = self.delay_loops.get(code)
        if loop is None:
            at = 2 if code[0] == 0xE6 else 1  # (out imm8, al or out dx, al)
            while code[at : at + 2] == b"\xeb\x00" and at < 8:
                at += 2
            loop = code[at] == 0xE2 and at + 2 + struct.unpack("b", code[at + 1 : at + 2])[0] <= 0
            # (at most 9 + 2 bytes: four jmp $+2 after out dx, al, then the loop)
            self.delay_loops[code] = loop
        if loop and uc.reg_read(UC_X86_REG_CX) > 1:
            uc.reg_write(UC_X86_REG_CX, 1)

    def _out(self, uc: Uc, port: int, size: int, value: int, _user: object) -> None:
        if self.opti_alias and port in (0x8022, 0x8024):
            port &= 0xFF
        if port == 0x98 and size == 1 and len(self.vectra_flash) == 0x40000:
            if (lines := value & 3) != self.vectra_lines:
                self.vectra_lines = lines
                banks = (self.vectra_flash[(b ^ lines) << 16 :][:0x10000] for b in range(4))
                self.mem_writes.append((0xFFFC0000, b"".join(banks)))
                uc.emu_stop()  # (_go writes it and continues right after this instruction)
            return
        if port == 0xEC and size == 1:
            self.ec_index, self.ec_seen = value & 0xFF, True
            return
        if port == 0xED and size == 1 and self.ec_index == 0x19 and self.vl82c480:
            # cache size 111b: the cache's data RAM in place of the DRAM, for POST to size it
            # (Quadtel at F000:8435, which clears it then) - there is none on this board.
            # Above 512 KB the DRAM stays: IBM's POST has its stack at 8000:8000 meanwhile
            self.ec_regs[0x19] = value & 0xFF
            self._dram_row0(value & 7 != 7, 0x80000)
        if port == 0xED and size == 1 and self.vl48x_shadow:
            if self.ec_index in self.ec_regs and self.ec_index:
                self.ec_regs[self.ec_index] = value & 0xFF
                if 0x0F <= self.ec_index <= 0x12:
                    self._vl48x_shadow()
            return
        if port == 0xED and self.ec_index == 0x11:
            self.ec_index = None
            self._e000_rom(value & 0xFF)
            return
        if port == 0xED and size == 1 and self.ec_index == 3 and self.scamp:
            self.scamp_mode = value & 0x0F
            self._dram_row0(self.scamp_mode not in (0x0A, 0x0B))  # (only banks 2 and 3: empty)
        if port == 0xED and size == 1 and self.ec_index == 4:
            self.ec_regs[self.ec_index] = value & 0xFF
        if self.sio_bridge is not None and size > 1 and self._sio_timer_port(port):
            self.sio_timer = value & 0xFFFF
            return
        if port == 0xC30 and self.alr:
            self.a20_fast = bool(value & 1)
            self._set_a20(self.a20_kbc or self.a20_fast)
        if port == 0xC01 and self.attribute_chip:
            self._attribute_mode(value)
        if self.fc_regs is not None and 0xFC20 <= port <= 0xFC2F and size == 1:
            self.fc_regs[self._fc_register(port)] = value & 0xFF
            if port >= 0xFC2E:
                self._fc_shadow()
            return
        if port in self.board_chips:
            for i in range(size):  # (a word: index and data, or a 16-bit address)
                if port + i in self.board_chips:
                    self.board_chips[port + i].write(port + i, value >> 8 * i & 0xFF)
            return
        if self.usb is not None and self.usb.write(port, size, value):
            return
        if self.hp_port and size == 1 and port - self.hp_port in (0, 1):
            if port == self.hp_port:
                self.hp_index = value & 0xFF
            else:
                self._hp_write(value & 0xFF)
            return
        if self.acer_flash and port == 0xEA:
            self.sio_gp_index = value & 0xFF
        elif self.acer_flash and port == 0xEB and self.sio_gp_index == 1:
            self.sio_gp1 = value & 0xFF
            self._flash_bank()
        if self.wd76c10:
            if port == 0xF073:
                self.wd76c10_open = value & 0xFF == 0xDA
            elif port in self.wd76c10 and size == 2 and self.wd76c10_open:
                self.wd76c10[port] = value & 0xFFFF
        if self.e0_latch is not None and port == 0xE0:
            self._e0_shadow(value & 0xFF)
            return
        if port in DELAY_PORTS:  # (nothing there: delays, millions in a row)
            self._end_delay_loop(uc)
            return
        if port == 0x84 and self.delay_84:
            self._end_delay_loop(uc)
        if self.flash_half and port == 0x94:
            self._flash_half(value & 0xFF)
        elif self.logic_chip and port == 0xF0 and value & 0xFF == 0x31:
            self.multiplier_set = self.multiplier_set or 1
        elif self.logic_chip and port == 0xF9:
            self._logic_chip_page(value)
        if port in (0x3F0, 0x3F1) and size == 1 and self._ali_sio_write(port, value & 0xFF):
            return
        if port in (0xC92, 0xCA1) and size == 1 and not self.pci_devices:
            self._eisa_shadow(port, value & 0xFF)
        if self.bank_chip and port in (0x26, 0x27):
            if port == 0x26:
                self.bank_index = value & 0xFF
            else:
                self.bank_regs[self.bank_index] = value & 0xFF
                if self.bank_index == 5:
                    self._flash_pins(~1 | value >> 5 & 1)
            return
        if self.a16_switch and port == 0xF000 and value & 0x20:
            self._a16_switch()
        if (
            self.chip_smbus
            and self.smbus_base is not None
            and 0 <= port - self.smbus_base < 16
            and self._chip_smbus_write(port - self.smbus_base, value & 0xFF)
        ):
            return
        if self.aladdin and (acpi_off := self._m7101_acpi_offset(port, size)) is not None:
            for i in range(size):
                byte = value >> 8 * i & 0xFF
                at = acpi_off + i
                self.m7101_acpi[at] = self.m7101_acpi[at] & ~byte if at < 2 else byte
            return
        if port in (0x2E, 0x4E) and size == 1:
            self.sio_index[port] = value & 0xFF
            return
        if port in (0x2F, 0x4F) and size == 1:
            key = self._sio_key(port - 1)
            self.sio_regs[key] = value & 0xFF
            if key[1] in (4, 0x0B) and key[2] in (0x30, 0x60, 0x61):
                self._ite_monitor_base(port - 1)
            return
        if port == 0xCF8 and size == 1:  # mechanism #2 (see _in)
            self.pci_cse = value & 0xFF
            return
        if port == 0xCFA and size == 1:
            self.pci_forward = value & 0xFF
            return
        if self.ite_monitor and 5 <= port - self.ite_monitor <= 6:
            port = 0x290 + port - self.ite_monitor  # (the monitor at the ITE's own base)
        if port == 0x295:
            self.hwmon_index = value & 0xFF
            # (Winbond: fan divisors 47h, bank select 4Eh, vendor ID 4Fh)
            if self.hwmon_winbond is None and value & 0x7F in HWMON_ITE_ONLY | HWMON_WINBOND_ONLY:
                self.hwmon_winbond = value & 0x7F in HWMON_WINBOND_ONLY
        if port == 0x296 and size == 1 and self.hwmon_index & 0x7F in self.hwmon_divisors:
            index = self.hwmon_index & 0x7F
            self.hwmon_divisors[index] = value & 0xF0 | 0x09 if index == 0x47 else value & 0xFF
        if port == 0x296 and self.hwmon_index & 0x7F == 0x4E:  # Winbond's bank select
            self.hwmon_bank = value & 0x07
        if (
            port == 0x296
            and self.hwmon_winbond is None
            and self.hwmon_index & 0x7F == 0x40
            and value & 0xFF in HWMON_WINBOND_CONFIG
        ):
            self.hwmon_winbond = True
        if port == 0x296 and self.hwmon_index & 0x7F == 0x40 and value & 0xFF == 0x01:
            self.hwmon_started = True  # (Winbond's start bit, or an ITE limit: see _in)
        if size == 1 and (reg := self._via_hwmon_index(port)) is not None:
            if reg not in VIA_HWMON or reg == 0x47:  # (the readings are the chip's own)
                self.via_hwmon[reg] = value & 0xFF
        if 0xC000 <= port <= 0xCFFF and self.pci_cse & 0xF0:
            if self.pam_valid and not self.pci_used:
                self._shadow_change(lambda: setattr(self, "pci_used", True))
            saved, self.pci_addr = self.pci_addr, self._mech2_address(port)
            try:
                self._pci_write(0xCFC + (port & 3), size, value)
            finally:
                self.pci_addr = saved
            return
        if port == 0x80 and self.stpc and value & 0xFF == 0x08:
            self._patch_msr_reads()  # (also when POST starts over: unpacked anew, CPUID_TEST)
        if port == 0x80 and value & 0xFF not in self.post_codes_seen:
            self.post_codes_seen.add(value & 0xFF)  # a new POST step: modules may be unpacked
            if self.msr_patches:
                self._patch_msr_reads()
            if self.on_post_step is not None:
                self.on_post_step()
            if value & 0xFF == 0xD6 and self.rom_sum_check:
                self._pass_rom_sum()
            if self.phoenix_rom:
                self._phoenix_cpu_search()
            self._note_cleared_screen()  # (what POST shows at each of its steps)
            # POST back in the ROM after a part that ran in RAM: the code translated so far
            # is dropped (outside the run; inside a hook it spoilt Unicorn's hook list).
            # Unicorn crashed (access violation) when a REP STOSD cleared memory holding
            # code that had run there: AMI on the VT693 board CBVC105E runs its boot block
            # at 0000:C000-FFFF, then clears segment 0
            cs = uc.reg_read(UC_X86_REG_CS)
            if cs < 0xA000:
                self.ran_in_ram = True
            elif cs >= 0xC000 and self.ran_in_ram:
                self.ran_in_ram, self.flush_pending = False, True
                uc.emu_stop()
        if port == 0x70:
            self.cmos_index, self.cmos_index_written = value & 0x7F, value & 0xFF
        elif port in (0x3C4, 0x3CE):  # sequencer / graphics controller: index (and data)
            regs, which = (self.vga_seq, 0) if port == 0x3C4 else (self.vga_gc, 1)
            self.vga_index[which] = value & (7 if port == 0x3C4 else 15)
            if size == 2:
                regs[self.vga_index[which]] = value >> 8 & 0xFF
        elif port in (0x3C5, 0x3CF):
            regs, which = (self.vga_seq, 0) if port == 0x3C5 else (self.vga_gc, 1)
            regs[self.vga_index[which]] = value & 0xFF
        elif (pm := self._pm_offset(port)) is not None and port != self._via_smi_port():
            # (VIA's software SMI command port, PM 2Fh, raises an SMI below)
            data = (value & ((1 << 8 * size) - 1)).to_bytes(size, "little")
            if self.via_pm_base and 0xE0 <= pm < 0xF0:
                for i, b in enumerate(data):
                    if pm + i < 0xF0:
                        self._via_smbus(pm + i, b)
                return
            if self.sis_phoenix and pm == 0x48 and self.pm_regs[0x42] & 0x21 == 0x21:
                # SiS: the SMI command port, enabled in 42h (bit 5, and bit 0 for all SMIs)
                self.pm_regs[0x40] |= 0x21  # SMICMD_STS, SMI_STS
                self.smm, self.smi_io = True, port << 16 | size << 1 | 1
                self._smi()
            if self.release_smi and pm == 4 and value & 0x04:  # GBL_RLS
                self.pm_regs[0x18] |= 0x01  # GLBSTS, BIOS_STS
                self._smi()
            for i, b in enumerate(data):
                if pm + i < len(self.pm_regs):
                    if self.release_smi and 0x28 <= pm + i < 0x2C:  # GLBCTL (an ICH's GPE0_STS)
                        self.pm_regs[pm + i] = b
                    elif self.release_smi and pm + i in (0x0C, 0x0D):  # GPSTS
                        self.pm_regs[pm + i] &= ~b & 0xFF
                    elif pm + i in (0x34, 0x35) and self._piix4_pm():
                        # a PIIX4's output pins (GPOREG), kept over a reset: MSI MS-6119 sets
                        # the CPU ratio there, resets and reads it back
                        self.pm_regs[pm + i] = b
                        if pm + i == 0x34 and self.acer_flash:
                            self.piix4_gpo0_low = not b & 1
                            self._flash_bank()
                    elif pm + i == 0x37 and self.acer_flash_512 and self._piix4_pm():
                        # GPO 26 and 24 are the flash's A17 and A18 (dx6gr109)
                        self.pm_regs[0x37] = b
                        self._flash_pins((b >> 2 & 1) + (b & 1) * 2)
                    elif (
                        pm + i in (SIS_PM_STATUS if self.sis_pm else PM_STATUS)
                        or pm + i in (0x18, 0x19)
                        and self._piix4_pm()
                    ):
                        self.pm_regs[pm + i] &= ~b & 0xFF
                    elif pm + i in (0x2C, 0x2D) and self._ich2_gpe1():
                        # ICH/ICH0/ICH2: GPE1_STS, the GPIO inputs' status (FSC D1372's boot
                        # block clears bits 6-7 and reads them back: set, it takes the
                        # recovery jumper as closed); an input that is high sets its bit again
                        high = self.ich_gpe1_inputs >> 8 * (pm + i - 0x2C) & 0xFF
                        self.pm_regs[pm + i] = self.pm_regs[pm + i] & ~b & 0xFF | high
                    else:
                        self.pm_regs[pm + i] = b
            if pm <= 5 < pm + size and self.pm_regs[5] & 0x20 and self.cmos[0x0B] & 0x20:
                # PM1 control bit 13, SLP_EN, with the RTC alarm interrupt on: power off,
                # wake on the alarm. ASRock K7Upgrade-600 does so at the end of POST with
                # the alarm a second ahead: a reboot, which the setup modules retry with
                # the CMOS kept. (Without the alarm: Intel PIIX4 boards write
                # 34h there during POST and go on.)
                self.stopped_reason = "reset"
                raise Stop()
        elif port == 0xCF9 and size == 1:  # reset control register: bit 2 resets (hard or
            self._reset_control(value)  # soft); the others are kept (bit 0: deturbo on the
            # 430LX/NX, which reads it back and clears it)
            self.reset_control = value & 0xFF
        elif port == 0xB2 or port == self._via_smi_port():
            if self.dell_nvram and port == 0xB2 and value & 0xFF == 0x67:
                self.apm_status = 0x00
            # APM control (or a VIA software SMI command, PM I/O 2Fh: TriGem Santa Fe, Wyse
            # Cx0): raises an SMI. There is no SMM here; a program that waits for the handler
            # with "jp $" (the handler clears PF in the saved flags) or "jne $" (it sets ZF:
            # Intel D845WR's boot block after copying its SMM code) goes on
            if self.smm:
                self._software_smi(port, value & 0xFF)
                return
            lin = self._code_address()  # (in protected mode too: Intel D845WR)
            flags = uc.reg_read(UC_X86_REG_EFLAGS)
            for off in (0, 1, 2):  # (after OUT imm8,AL or OUT DX,AL)
                code = bytes(uc.mem_read(lin + off, 2))
                if code == b"\x7a\xfe":
                    uc.reg_write(UC_X86_REG_EFLAGS, flags & ~0x04)
                    break
                if code == b"\x75\xfe":
                    uc.reg_write(UC_X86_REG_EFLAGS, flags | 0x40)
                    break
            # "not cx / jcxz out / not cx / jmp back" (after a delay OUT to EDh): the handler
            # sets the saved CX to FFFFh (Apricot HN440's PhoenixBIOS, after copying its SMM code)
            if SMI_CX_WAIT in bytes(uc.mem_read(lin, 8 + len(SMI_CX_WAIT))):
                uc.reg_write(UC_X86_REG_CX, 0xFFFF)
        elif port == 0x1ED:
            self.headland_index = value & 0xFF
        elif port == 0x1EF:
            self.headland[self.headland_index] = value & 0xFF
        elif port == 0xB3:
            self.apm_status = value & 0xFF
        elif port in (0x72, 0x74):
            self.cmos_hi_index = value & 0x7F
        elif port in (0x73, 0x75):
            self.cmos_hi[self.cmos_hi_index] = value & 0xFF
        elif port == 0x71 and (bank := self._sis_rtc_bank()) is not None:
            bank[self.cmos_index & 0x7F] = value & 0xFF
        elif port == 0x71 and self._rtc_upper_bank():
            self.cmos_hi[self.cmos_index & 0x7F] = value & 0xFF
        elif port == 0x71:
            self.cmos[self.cmos_index & 0x7F] = value & 0xFF
            self.cmos_polls = 0
            if (
                self.cmos_index & 0x7F == 0x32
                and value & 0xFF == 0x20
                and self.cmos[9] >= 0x80
                and self.late_bios
            ):
                # the century set to 20 as POST loads its defaults, with the emulated clock in
                # the 1980s-90s: a clock that lost its battery reads year 00 by then (Hi-Flex
                # boards of about 2000 showed "Fri Jan 01,2094")
                self.cmos[9] = 0x00
            if self.cmos_index & 0x7F == 0x0B and value & 0x40 and self.timer_irq:
                self.rtc_pending = True  # periodic interrupt on: the first one comes soon
                self._want_hook("irq0_hook")
        elif port == 0x63 and value & 0xFF == 0x89:  # an XT's 8255: A, C in (B out)
            self.xt_ppi = True
        elif port in (0x228, 0x240) and self.xt_ppi:
            # an XT's CMOS clock at 228h (index) and 240h (data) - Emerson's Phoenix XT BIOS
            # 1.13 with Quadtel's setup; 220h selects the ROM bank -: the one at 70h/71h
            self._out(uc, 0x70 if port == 0x228 else 0x71, size, value, _user)
        elif port == 0x61:
            # bits 0-3 are written; 4-7 are status (refresh, timer 2, parity and I/O check
            # errors: none here)
            if value & 3 == 3 and self.port61 & 3 != 3:  # the speaker on
                self.beep_from = self.refresh_reads
            elif value & 3 != 3 and self.port61 & 3 == 3:  # and off: a beep if it was long
                if self.refresh_reads - self.beep_from >= BEEP_READS:
                    self.beeps += 1
                if self.beeps > BEEPS:  # (an error beeped over and over: POST goes no further)
                    self.stopped_reason = "beeping without end (a POST error)"
                    uc.emu_stop()
            self.port61 = self.port61 & 0x30 | value & 0x0F
            # gate on: channel 2 counts down. The hook stays while a program toggles the gate
            # (a beep does so thousands of times) and is removed between two runs.
            opened = value & 1 and not self.pit_active
            self.pit_active = bool(value & 1)
            self.pit_used_in_slice = self.pit_used_in_slice or self.pit_active
            if opened:
                self.pit_idle, self.pit_parked = 0, False
                self.pit2_gate_reads = self.refresh_reads
            if self.pit_active and self.pit_hook is None and not self.pit_parked:
                self._want_hook("pit_hook")
        elif port in (0x3B4, 0x3D4):
            self.crtc[port][0] = value & 0xFF
        elif port in (0x3B5, 0x3D5):
            index, regs = self.crtc[port - 1]
            regs[index & 0x1F] = value & 0xFF
        elif port == 0x3C8:  # DAC write index, then red, green, blue
            self.dac_index = [value & 0xFF, 0]
        elif port == 0x3C9:
            index, part = self.dac_index
            rgb = list(self.dac[index])
            rgb[part] = value & 0x3F
            self.dac[index] = tuple(rgb)
            self.dac_index = [(index + (part == 2)) & 0xFF, (part + 1) % 3]
        elif port == 0x20 and value & 0xFF == 0x20 and self.irq0_nested:
            # the timer's end of interrupt inside IRQ 1's handler: IRQ 0 ends, IRQ 1 is
            # still in service
            self.irq0_in_service = self.irq0_nested = False
        elif port == 0x20 and (value & 0xFF in (0x20, 0x61) or value & 0x10):
            self.irq1_in_service = False  # end of interrupt (or the PIC initialised)
            self.irq0_in_service = self.irq0_nested = False
            if value & 0x10:
                self.pic_ocw3 = None
            self._irq1_again()
        elif port == 0x20 and value & 0x18 == 0x08 and value & 2:  # OCW3: read ISR or IRR
            self.pic_ocw3 = bool(value & 1)
        elif port == 0x21:
            self.pic_mask = value & 0xFF
            self._fdc_check()
            self._irq1_again()
        elif port == 0xA1:
            self.pic2_mask = value & 0xFF
        elif port == 0xF2 and self.acc_regs is not None:
            self.acc_index = value & 0xFF
        elif port == 0xF3 and self.acc_regs is not None:
            self.acc_regs[self.acc_index] = value & 0xFF
            if self.acc_index == 0x12:
                self._acc_rom_window(bool(value & 0x20))
        elif port == 0x80:  # POST code: a moment to look at the screen
            self.dma_pages[0] = value & 0xFF
            if size == 2:  # (a word: 81h too, see _in)
                self.dma_pages[1] = value >> 8 & 0xFF
            self._start_typing()
            self._irq1_again()  # (e.g. back from a memory test in protected mode)
            if self.k7_mtrr:
                self._k7_poll()
                self._k7_smram()
        elif 0x81 <= port <= 0x8F:  # DMA page registers (POST tests that they read back)
            self.dma_pages[port - 0x80] = value & 0xFF
            if size == 2 and port < 0x8F:
                self.dma_pages[port - 0x7F] = value >> 8 & 0xFF
        elif self._dma_register(port) is not None and size == 1:
            self._dma_access(port, value)
        elif port in (0x0C, 0x0D, 0xD8, 0xDA):  # clear flip-flop / master clear
            self.dma_flipflop[port >= 0xD8] = False
        elif port == 0x0B and size == 1:
            self.dma_modes[value & 3] = value & 0xFF
        elif port == 0x09 and size == 1 and value & 4:
            self._dma_request(value & 3)
        elif port == 0xCF8 and size == 4:
            self.pci_addr = value
            used = self.pam_valid and (self.pci_used or bool(value & 0x80000000))
            if used != self.pci_used:
                self._shadow_change(lambda: setattr(self, "pci_used", used))
        elif 0xCFC <= port <= 0xCFF:
            self._pci_write(port, size, value)
        elif port == 0x64:
            # (only for the self-test: AMI WinBIOS 95 fails when other commands show it)
            self.kbc_ibf = value & 0xFF == 0xAA
            self._kbc_command(value & 0xFF)
        elif port == 0x60:
            self._kbc_data(value & 0xFF)
        elif port == 0x3F2:  # digital output: leaving reset (bit 2) raises IRQ 6
            if value & 4 and not self.fdc_dor & 4:
                self.fdc_reset_sense, self.fdc_results, self.fdc_cmd = 4, [], []
                self.fdc_waking = 2
                self._fdc_irq()
            self.fdc_dor = value & 0xFF
            self._fdc_check()
        elif port == 0x3F5:
            self._fdc_write(value & 0xFF)
        elif not self.pci_devices and (port == 0x28 or port == 0x2A and self.um8498_phase == 2):
            self._um8498_out(port, value & 0xFF)
        elif port == 0x22:
            self.ali_index = value & 0xFF
        elif self.ali and port in (0xF4, 0xF8):
            self.ali_ide[port] = value & 0xFF
        elif self.ali and port == 0xFC:
            if self.ali_ide[0xF4] == 0x30 and self.ali_ide[0xF8]:
                self.ali_ide_regs[self.ali_ide[0xF8]] = value & 0xFF
        elif port == 0x23:
            if self.ali_index == 0x42 and value & 0x0F and self.esc_flash:
                self._esc_flash()
            self._ali_write(value & 0xFF)
        elif port in (0x24, 0x26) and size == 2 and self.vesuvius is not None:
            if port == 0x24:
                self.vesuvius_index = value & 0xFFFF
            else:
                self.vesuvius[self.vesuvius_index] = value & 0xFFFF
                if self.vesuvius_index in (0x200, 0x201):
                    self._vesuvius_shadow(self.vesuvius)
                elif self.vesuvius_index in VESUVIUS_BANKS:
                    self._vesuvius_banks(self.vesuvius)
        elif port == 0x24 and not self.pci_devices and not self.ali_unlocked:
            self.opti_regs[self.ali_index] = value & 0xFF
            self.opti_wrote = True
            if self.ali_index in (0x04, 0x05, 0x06):
                self._opti_shadow()
            elif self.ali_index in (0x22, 0x23, 0x26):
                if self.e0_latch is None:
                    self._opti895_shadow()
        elif port == 0xA8:
            self.via_index = value & 0xFF
        elif port == 0xA9:
            self.via_regs[self.via_index] = value & 0xFF
            self.via_wrote = True
            if self.via_index in (0x30, 0x31, 0x32):
                self._via_shadow()
        elif port == 0x92:
            self.a20_fast = bool(value & 2)
            self._set_a20(self.a20_kbc or self.a20_fast)
            fast_reset, self.port92_bit0 = value & 1 & ~self.port92_bit0, value & 1
            if fast_reset:  # (bit 0 going up: NEC Ready 325, which halts then)
                self._reset_line()
        elif self.smbus_base is not None and 0 <= port - self.smbus_base < 16:
            self._smbus_write(port - self.smbus_base, value & 0xFF)
        elif self.dma_high is not None and port in ESC_DMA_COUNTS:
            self.dma_high[ESC_DMA_COUNTS[port]] = value & 0xFF
        elif 0x481 <= port <= 0x48F or (
            self.dma_pages_ext and (0x401 <= port <= 0x40F or 0x4C1 <= port <= 0x4CF)
        ):
            self.dma_pages[port & 0x0F] = value & 0xFF
        elif (
            self.smbus_base is None
            and size == 1
            and value & 0xFF in (0xFF, 0x1E)
            and (port >= 0x400 and not port & 0x0F and not 0xCF8 <= port <= 0xCFF)
        ):
            # an SMBus host whose PCI function is not emulated: POST clears its status at
            # base+0 with FFh before each transfer (Acer DX34R111 at F100h, DX6GR109 at
            # 0800h, ICH layout), or its four end bits with 1Eh (Supermicro P6DGH at 440h),
            # and waits for the status to read 0
            self.smbus_base = port
            self._smbus_write(0, value & 0xFF)
        elif port == 0x43 and value >> 6 == 0 and not value & 0x30:  # latch channel 0
            self._latch_pit0()
        elif port == 0x43 and value >> 6 == 3:  # the 8254's read-back command
            if value & 0x02 and not value & 0x20:
                self._latch_pit0()
            if value & 0x02 and not value & 0x10:  # (the status comes before the count)
                mode = 3 if self.pit0_mode is None else self.pit0_mode
                self.pit0_status = self.pit0_output << 7 | self.pit0_access << 4 | mode << 1
        elif port == 0x43 and value >> 6 == 0 and value & 0x30 and not self.timer_irq:
            self.pit0_access, self.pit0_read_high, self.pit0_latch = value >> 4 & 3, False, None
            self.pit0_square = value >> 1 & 3 == 3
        elif port == 0x43 and value >> 6 == 0 and value & 0x30 and self.timer_irq:
            self.pit0_access, self.pit0_read_high, self.pit0_latch = value >> 4 & 3, False, None
            self.pit0_square = value >> 1 & 3 == 3
            # channel 0 mode: counting stops until the count is written; in modes 2 and 3 the
            # output goes high at once, a rising edge on IRQ 0
            self.pit0_mode, self.pit0_running, self.pit0_write_high = value >> 1 & 7, False, False
            if self.pit0_mode & 3 in (2, 3):
                self._raise_irq0()
            elif self.pit0_mode == 0:
                # the output goes low: a tick from before that was not taken yet is lost (the
                # Aptiva 2144's POST masks IRQ 0 with one pending and then tests mode 0)
                self.irq0_pending = False
            self.pit0_short = 0
        elif port == 0x40 and not self.timer_irq:
            self._pit0_load(value & 0xFF)
        elif port == 0x40 and self.timer_irq and self.pit0_mode is not None:
            self._pit0_load(value & 0xFF)
            count = (value & 0xFF) << (0 if self.pit0_access == 1 else 8)
            if self.pit0_access == 3:
                count |= self.pit0_low
            self.pit0_write_high = not self.pit0_write_high and self.pit0_access == 3
            if self.pit0_write_high:
                self.pit0_low = value & 0xFF
            else:  # low and high byte written: the channel counts
                self.pit0_running = True
                if self.pit0_mode == 0:  # (one interrupt, a whole count from here)
                    self.refresh_toggles = 0
                    if 0 < count < 0x100:
                        # (over long before a slice is: about an instruction for each clock.
                        # Microtec's POST wants 2Ch to end within 44 passes of a loop, and
                        # FFh not within 12; early Award loads 0008h in its test for
                        # unexpected interrupts)
                        self.pit0_short = count
                        self._want_hook("irq0_hook")
        elif port == 0x43 and value >> 6 == 1 and not value & 0x30:  # latch channel 1
            # the refresh counter runs on: each latch sees it further down (the AT timer test
            # loads 0, then FFh, and wants every bit to be seen set, then cleared - Quadtel)
            self._pit1_step()
            self.pit1_latch, self.pit1_read_high = self.pit1_count, False
        elif port == 0x43 and value >> 6 == 1:  # channel 1 mode: a new count follows
            self.pit1_access, self.pit1_write_high, self.pit1_read_high = (
                value >> 4 & 3,
                False,
                False,
            )
            self.pit1_mode = value >> 1 & 3
            self.pit1_latch = None
        elif port == 0x41:
            if self.pit1_access == 1 or (self.pit1_access == 3 and not self.pit1_write_high):
                self.pit1_reload = (
                    self.pit1_reload & 0xFF00 | value & 0xFF
                    if self.pit1_access == 3
                    else value & 0xFF
                )
            else:
                self.pit1_reload = self.pit1_reload & 0xFF | (value & 0xFF) << 8
            if self.pit1_access == 3:
                self.pit1_write_high = not self.pit1_write_high
            self.pit1_count = self.pit1_reload
        elif port == 0x43 and value >> 6 == 2 and not value & 0x30:  # latch channel 2
            self._pit_used()
            if self.pit_active:  # (counting: a few ticks on at least, as the code to here
                # took that long; Copam PC-501's timer test latches right after the count)
                self.pit_cycles = max(self.pit_cycles, PIT2_LATCH_CYCLES)
            self.pit2_latch, self.pit_read_high = self._pit_value(), False
        elif port == 0x43 and value >> 6 == 2:  # channel 2 mode: a new count follows
            self.pit_read_high = self.pit_write_high = False
            self.pit2_access, self.pit2_latch = value >> 4 & 3, None
            self.pit2_mode = value >> 1 & 3
            self._pit_used()
        elif port == 0x42 and self.pit2_access in (1, 2):  # one byte: the whole count
            self._pit_used()
            self.pit_reload = value & 0xFF if self.pit2_access == 1 else (value & 0xFF) << 8
            self.pit_cycles = 0
        elif port == 0x42:
            self._pit_used()
            if self.pit_write_high:
                self.pit_reload = self.pit_reload & 0xFF | (value & 0xFF) << 8
                self.pit_cycles = 0
            else:
                self.pit_reload = value & 0xFF
            self.pit_write_high = not self.pit_write_high
        elif (base := self._ich_gpio_base()) and 0 <= (off := port - base) < 0x40:
            for i in range(min(size, 0x40 - off)):
                self.ich_gpio[off + i] = value >> 8 * i & 0xFF

    def _reset_line(self) -> bool:
        """The CPU's reset line is pulsed (by the 8042 or port 92h); True if that is done here."""
        if self.kbc_reset_in_place:  # only the CPU is reset (MR BIOS gets
            self.cpu_reset_pending = True  # back from protected mode that way, with a CMOS
            self.uc.emu_stop()  # shutdown code): it starts again at F000:FFF0, memory and
            return True  # chipset stay as they are
        if self.cmos[0x0F] == 0:  # reset line pulsed for a restart (with a
            self.stopped_reason = "reset"  # CMOS shutdown code it returns from protected mode)
            raise Stop()
        return False

    def _rtc_period_over(self) -> bool:
        """Whether the clock's periodic flag has come since the last look at register C."""
        rate = self.cmos[0x0A] & 0x0F
        looked, self.rtc_flag_refresh = self.rtc_flag_refresh, self.refresh_reads
        if not rate:
            return False
        if looked == self.refresh_reads or rate < 3:  # (nothing else tells the time)
            return self.rtc_flag_reads % 8 == 0
        # a loop that counts refresh toggles between two flags (Olivetti PCS-11: "Timer Sync
        # Error" unless they match): 2 ** (rate - 1) cycles of 32768 Hz
        if self.refresh_reads - self.rtc_period_from < (1 << rate - 1) * REFRESH_PER_RTC_CYCLE:
            return False
        self.rtc_period_from = self.refresh_reads
        return True

    def _kbc_command(self, cmd: int) -> None:
        """8042 keyboard controller commands (port 64h) as POST uses them."""
        if cmd == 0xFE and self._reset_line():
            return
        if cmd in (0xB3, 0xBB) and self.kbc_halves:
            self._kbc_half(cmd == 0xBB)
        if cmd in (0xAD, 0xAE):  # disable / enable the keyboard
            self.kbc_command_byte = self.kbc_command_byte & ~0x10 | (0x10 if cmd == 0xAD else 0)
            if cmd == 0xAD and self.kbc_queue == [0xFA, 0xAA] and not self.kbc_aux:
                # just reset: its self-test takes half a second, the result comes once it is
                # enabled again (Fujitsu Siemens D1875 takes no key before it has seen that)
                self.kbc_queue, self.kbd_tested = [0xFA], True
            elif cmd == 0xAE and self.kbd_tested:
                self._want_hook("irq_hook")
        replies = {
            0x20: [self.kbc_command_byte],
            0xAA: [0x55],
            0xAB: [0x00],
            0xAC: [],
            0xC0: [self.kbc_input_port],
            0xD0: [0xDD | (2 if self.a20_kbc else 0)],
            0xE0: [0x00],
            0xCA: [self.kbc_mode],
            # AMI: set / clear an output pin (a speed switch, on AIO45 one around the accesses
            # to the flash chip), answered with a byte that PNTHI-07's WinBIOS 95 and AIO45's
            # POST wait for and ignore (S721's too)
            0xC4: [0x00],
            0xC5: [0x00],
            0xCC: [0x00],
            0xCD: [0x00],
            0xD5: [0x41],  # (AST's controller: POST beeps its fatal code without it)
            # Tulip's Phoenix (cat28f010) asks its controller with 80h / 96h and waits for a
            # byte: 80h bit 7 clear, nothing to set up (with 97h/9Ah); 96h bit 7 set, no
            # system manager password (clear: setup asks for it)
            0x80: [0x00],
            0x96: [0x80],
        }  # AMI: read the controller mode (bit 0: PS/2)
        if 0xA0 <= cmd <= 0xBF and cmd not in replies and cmd not in (0xA7, 0xA8, 0xAD, 0xAE):
            # AMI keyboard controllers (MegaKey) answer their extra commands, e.g. A1h version
            replies[cmd] = [self.kbc_version if cmd == 0xA1 else 0x00]
        if 0x21 <= cmd <= 0x3F:  # read a byte of the internal RAM (AMI WinBIOS 12/15/93
            replies[cmd] = [self.kbc_ram[cmd & 0x1F]]  # restarts POST if none comes)
        if cmd in replies:  # a command without reply leaves a waiting byte (e.g. a key) alone
            self.kbc_queue, self.kbc_aux = list(replies[cmd]), False
            self.reply_grace = 16
        # the self-test's 55h comes a moment later (DTK's Phoenix 1.10 reads port 60h once
        # right after the command, a dummy read, and then waits for the reply), and so does the
        # input port (NEC's Phoenix of 1993: the same with C0h)
        later = cmd in (0xAA, 0xC0) or (self.kbc_reply_later and cmd in replies)
        self.kbc_busy = 2 if later else 0
        if cmd == 0xC0:  # (seen by a read that does not wait for it: AMI's POST of 1992 asked
            self.kbc_last = self.kbc_input_port  # to unlock the keyboard, ch-498b)
        self.kbc_command = (
            cmd if cmd in (0xCB, 0xD1, 0xD2, 0xD3, 0xD4) or (0x60 <= cmd <= 0x7F) else 0
        )

    def _kbc_data(self, value: int) -> None:
        cmd, self.kbc_command = self.kbc_command, 0
        self.kbc_aux = False
        if cmd == 0x60:  # write command byte
            self.kbc_command_byte = value
            self._irq1_again()
        elif 0x61 <= cmd <= 0x7F:  # write a byte of the internal RAM
            self.kbc_ram[cmd & 0x1F] = value
        elif cmd == 0xCB:  # AMI: write the controller mode
            self.kbc_mode = value
            if not self.kbc_queue:
                # the controller answers with the interface it now has, 24h PS/2 or 21h AT:
                # Tiga TG-810M's boot block waits for it and halts without
                self.kbc_queue, self.kbc_aux = [0x24 if value & 1 else 0x21], False
        elif cmd == 0xD1:  # write output port: bit 1 is the A20 gate
            self.a20_kbc = bool(value & 2)
            self._set_a20(self.a20_kbc or self.a20_fast)
        elif cmd in (0xD2, 0xD3):  # echo as if the keyboard / mouse had sent it
            self.kbc_queue = [value]
        elif cmd == 0xD4:  # to the PS/2 mouse: reset passes its self-test, ID 0 (standard mouse)
            self.kbc_queue = {0xFF: [0xFA, 0xAA, 0x00], 0xF2: [0xFA, 0x00]}.get(value, [0xFA])
            self.kbc_aux = True
            self._want_hook("aux_hook")
        else:  # to the keyboard: acknowledged, reset also passes its self-test
            self.kbc_queue = {0xFF: [0xFA, 0xAA], 0xEE: [0xEE], 0xF2: [0xFA, 0xAB, 0x83]}.get(
                value, [0xFA]
            )
            self.reply_grace = max(self.reply_grace, self.keyboard_grace)
            if self.ibm_vl48x or self.fc_regs is not None:
                # (IBM's POST throws away what is in the output buffer while it waits for the
                # controller to take the byte: the acknowledgement comes after that)
                self.kbc_busy = 2

    # --- snapshots --------------------------------------------------------------------------

    def snapshot(self) -> tuple:
        """Memory, CPU and machine state, e.g. after POST or with setup on the screen, to run
        several sessions from (run() from an entry point or resume() where it stopped)."""
        state = {
            k: copy.deepcopy(v)
            for k, v in self.__dict__.items()
            if k
            not in (
                "uc",
                "_low",
                "_hma",
                "vga_read_hook",
                "pit_hook",
                "irq_hook",
                "irq0_hook",
                "dram_hook",
                "row_hook",
                "aux_hook",
                "ali_alias_hook",
                "attribute_hook",
                "alias_hook",
                "retired_hooks",
                "hook_generation",
                "wanted_hooks",
                "in_emulation",
                "disasm",
                "disasm_detail",
                "block_cycles",
                "graphics_grid",
                "_rdtsc_callback",
            )
        }
        return bytes(self.uc.mem_read(0, self.ram_top)), state, self.uc.context_save()

    def restore(self, snap: tuple) -> None:
        memory, state, cpu = snap
        self._retire("pit_hook")
        self._retire("irq_hook")
        self._retire("irq0_hook")
        self._retire("dram_hook")
        self._retire("row_hook")
        self._retire("alias_hook")
        self._retire("attribute_hook")
        self._remove_retired_hooks()
        self._set_a20(state["a20"])
        self.uc.mem_write(0x100000, memory[0x100000:])  # with A20 off this hits low memory,
        self.uc.mem_write(0, memory[:0x100000])  # which is then rewritten
        self.__dict__.update({k: copy.deepcopy(v) for k, v in state.items()})
        self.uc.context_restore(cpu)
        self._hook_planes()
        restored = list(self.protected)
        self.protected = [not p for p in restored]  # force mem_protect to the restored state
        self._protect()
        _flush_tb(self.uc)  # code translated after the snapshot may have been overwritten

    # --- run --------------------------------------------------------------------------------

    def use_processor(self, chosen: tuple[int, bool] | None) -> None:
        """The processor a driver chose from the BIOS's own table (ami.cpu_signature): its
        signature in EDX at reset and in CPUID 1; an AMD one where the BIOS lists no Intel
        processor (an Athlon then, as for a BIOS without Intel's vendor string). A board that
        takes only a Pentium 4 keeps its Northwood (cpu_p4_signature)."""
        if chosen is None or self.cpu_p4_signature:
            self.reset_edx = None
            return
        self.reset_edx, amd = chosen
        if amd and not self.cpu_amd:
            self.cpu_amd, self.cpu_brand = True, "AMD Athlon(tm) Processor"

    def _reset_signature(self) -> int:
        if self.reset_edx is not None:
            return self.reset_edx
        p4 = self.cpu_p4_signature and not self.cpu_amd
        return self.pentium_4.signature if p4 else 0x0435

    def run(
        self, cs: int, ip: int, ss: int = 0x0030, sp: int = 0x0100, ds: int = 0x40, es: int = 0
    ) -> Screen:
        uc = self.uc
        self.from_reset = (cs, ip) == (0xF000, 0xFFF0)
        if self.from_reset and self.cpu_p4_signature and not self.cpu_amd:
            uc.reg_write(UC_X86_REG_EDX, self.pentium_4.signature)  # (as after power-on)
        if self.from_reset and self.reset_edx is not None:
            uc.reg_write(UC_X86_REG_EDX, self.reset_edx)
        if self.from_reset:
            if self.cr0_at_reset:
                uc.reg_write(UC_X86_REG_CR0, self.cr0_at_reset)
            vector = bytes(uc.mem_read(0xFFFF0, 5))
            if vector[0] == 0xEA and int.from_bytes(vector[3:5], "little") < 0xC000:
                # a far jump into RAM: the file is not the top of a BIOS image (a part of one,
                # Tulip TC38's TULIP1.BIN), and the code would run off into empty memory
                raise ValueError(
                    "the reset vector (16 bytes before the end) jumps to "
                    f"{vector[4]:02X}{vector[3]:02X}:{vector[2]:02X}{vector[1]:02X}"
                    ", outside the ROM: this file is not the top of a BIOS "
                    "image (perhaps only a part of the ROM, or one of two chips)"
                )
        for reg, val in (
            (UC_X86_REG_CS, cs),
            (UC_X86_REG_DS, ds),
            (UC_X86_REG_ES, es),
            (UC_X86_REG_SS, ss),
            (UC_X86_REG_SP, sp),
        ):
            uc.reg_write(reg, val)
        if self.from_reset and self.alias_start:
            self._reset_alias()
            return self._go(0xFFFF0000 + ip)
        return self._go((cs << 4) + ip)

    def resume(self) -> Screen:
        """Continue where the program stopped to wait for a key (after giving it keys): the
        INT 16h call it was making is repeated."""
        uc = self.uc
        cs, ip = uc.reg_read(UC_X86_REG_CS), uc.reg_read(UC_X86_REG_IP)
        waiting = self.stopped_reason in ("waiting for a key", "polling the keyboard")
        if waiting and bytes(uc.mem_read((cs << 4) + ip - 2, 2)) == bytes([0xCD, 0x16]):
            ip -= 2
        self.stopped_reason, self.key_polls = "", 0
        if self.msr_patches and self.cpu_p4_signature:
            self._patch_msr_reads()  # (a setup unpacked after POST's last step: D1875)
        return self._go((cs << 4) + ip)

    def _unfetch(self) -> tuple[int, bytes]:
        """Before a shadow switch: (address, the code the CPU has fetched there), with
        bytes left over from the last switch taken out of memory again."""
        pc = self._code_address()
        if self.prefetched is not None:
            at, fetched, beneath = self.prefetched
            self.prefetched = None
            self.uc.mem_write(at, beneath)
            if at <= pc < at + len(fetched):
                return pc, fetched[pc - at :]
        try:
            return pc, bytes(self.uc.mem_read(pc, PREFETCH))
        except UcError:
            return pc, b""

    def _prefetch(self, fetched: tuple[int, bytes]) -> None:
        """After a shadow switch that changed the code right ahead: it runs as fetched."""
        pc, code = fetched
        if not code or not SHADOW_BASE <= pc < 0x100000 - len(code):
            return
        now = bytes(self.uc.mem_read(pc, len(code)))
        if now != code:
            self.uc.mem_write(pc, code)
            self.prefetched = (pc, code, now)
            _flush_tb(self.uc)

    def _waits_for_reset(self) -> bool:
        """The program spins on "jmp $" (EB FE) or "loop $" (E2 FE) with interrupts off, before
        POST's first restarts: only a hardware reset ends that (MSI MS-6119's boot block, with
        an empty CMOS, notes the CPU ratio there and resets the PC through a chipset pin). A
        third and later time only while the program gets on, that is, notes something else in
        the CMOS each time (P4S61's sets its clock generator in six steps, one per start)."""
        if self.uc.reg_read(UC_X86_REG_EFLAGS) & 0x200 or (
            self.spin_resets >= 2
            and (self.spin_resets >= 8 or self._cmos_notes() == self.spin_cmos)
        ):
            return False
        try:
            return bytes(self.uc.mem_read(self._code_address(), 2)) in (b"\xeb\xfe", b"\xe2\xfe")
        except UcError:
            return False

    def _cmos_notes(self) -> bytes:
        """The CMOS without the running time and the clock's own registers (P4S61 counts its
        steps in 06h, the day of the week)."""
        return bytes(self.cmos[5:0x0A] + self.cmos[0x0E:])

    def _rtc_seconds(self) -> int:
        """The clock's seconds (BCD): they advance as they are read, by 1 per 20 reads."""
        self.rtc_reads += 0 if self.rtc_frozen else 1
        sec = (self.rtc_reads // 20) % 60
        return (sec // 10) << 4 | sec % 10

    def _cpu_reset(self) -> None:
        """The CPU after a reset: real mode at F000:FFF0, interrupt table at 0."""
        uc = self.uc
        self.cpu_reset_pending = False
        if (clock := self.smbus_devices.get(0x69)) is not None:
            # the clock generator: a frequency set with bit 6 of 0Ah/0Bh is in effect after
            # the reset, bit 5 (845d33's boot block writes 48h, resets and reads bit 5 back;
            # clear, it set the clock again and reset for ever)
            for reg in (0x0A, 0x0B):
                if clock[reg] & 0x40:
                    clock[reg] |= 0x20
        uc.reg_write(UC_X86_REG_CR0, self.cr0_at_reset or uc.reg_read(UC_X86_REG_CR0) & ~1)
        uc.reg_write(UC_X86_REG_IDTR, (0, 0, 0x3FF, 0))
        for reg in (
            UC_X86_REG_DS,
            UC_X86_REG_ES,
            UC_X86_REG_SS,
            x86_const.UC_X86_REG_FS,  # (J-Bond: FFFFh left by POST's register test
            x86_const.UC_X86_REG_GS,  # faults when popped in protected mode)
        ):
            uc.reg_write(reg, 0)
        uc.reg_write(UC_X86_REG_CS, 0xF000)
        uc.reg_write(UC_X86_REG_EIP, 0xFFF0)
        uc.reg_write(UC_X86_REG_EFLAGS, 2)
        # the CPU's signature after a reset (a 486; MR BIOS keeps it in port 85h and checks it)
        uc.reg_write(UC_X86_REG_EDX, self._reset_signature())
        if bytes(uc.mem_read(0xF0000, 0x10000)) != bytes(uc.mem_read(0xFFFF0000, 0x10000)):
            self._reset_alias()
        _flush_tb(self.uc)

    def _eip_back(self, uc: Uc, addr: int, size: int, eip: int) -> None:
        if not self.eip_restored:  # (once: the code may come to this address itself later)
            self.eip_restored = True
            uc.reg_write(UC_X86_REG_EIP, eip)

    def _reset_alias(self, base: int = 0xFFFF0000) -> None:
        """After a reset the CPU runs the ROM at 4 GB (CS F000h with the base FFFF0000h) until
        the first far jump, not the copy shadowed at F0000h, which POST may have changed:
        Dell's Phoenix 1.10 puts a jump to its reset there. The base is set through a
        descriptor for selector F000h, written for a moment (a 16-bit code segment), with
        protected mode switched on and off around the load."""
        uc, scratch = self.uc, 0x80000
        saved, gdtr = bytes(uc.mem_read(scratch, 8)), uc.reg_read(UC_X86_REG_GDTR)
        uc.mem_write(
            scratch, struct.pack("<HHBBBB", 0xFFFF, 0, base >> 16 & 0xFF, 0x9B, 0, base >> 24)
        )
        uc.reg_write(UC_X86_REG_GDTR, (0, scratch - 0xF000, 0xF007, 0))
        cr0 = uc.reg_read(UC_X86_REG_CR0)
        uc.reg_write(UC_X86_REG_CR0, cr0 | 1)
        uc.reg_write(UC_X86_REG_CS, 0xF000)
        uc.reg_write(UC_X86_REG_CR0, cr0 & ~1)
        uc.reg_write(UC_X86_REG_GDTR, gdtr)
        uc.mem_write(scratch, saved)
        self.cs_base = base
        self.cs_alias = True  # (until the code leaves the 4 GB alias: _alias_left)
        self._want_hook("alias_hook")

    def _alias_left(self, uc: Uc, addr: int, size: int, generation: int) -> None:
        if (
            generation == self.hook_generation["alias_hook"]
            and not 0 <= addr - self.cs_base < 0x10000
        ):
            self.cs_alias = False
            self._park("alias_hook")

    def _invalid(self, uc: Uc, _user: object) -> bool:
        """Instructions Unicorn does not know: MOV to and from the 486's test registers
        (_test_register). Anything else goes to an Invalid-Opcode handler the ROM installed
        itself, as the CPU raises exception 6 (MR BIOS V1.41: "lock nop" at F000:A1C5 after
        putting its handler into vector 6); without one it stays an invalid
        instruction."""
        try:
            pc = self._code_address()
            code = bytes(uc.mem_read(pc, 3))
        except UcError:
            return False
        if code[:2] == b"\x0f\xaa" and self.smm_outside is not None:  # RSM
            self.rsm_pending = True
            uc.emu_stop()
            return True
        if code[:2] in UMOV_OPCODES and code[2] < 0xC0 and self._umov(uc, pc, code[1]):
            return True
        if not self._test_register(uc):
            if self.invalid6 < 8 and uc.reg_read(UC_X86_REG_CR0) & 1:
                # (in protected mode through the IDT: the early Award 286 BIOS's test)
                if self._deliver_pm(uc, 6):
                    self.invalid6 += 1
                    return True
                return False
            if self.invalid6 < 8 and self._int6_installed() and self._deliver(uc, 6):
                self.invalid6 += 1  # (a ROM faulting in a loop must not spin for ever)
                return True
            return False
        return True

    def _test_register(self, uc: Uc) -> bool:
        """MOV to or from a test register (0F 24 / 0F 26, also with an operand-size prefix) at
        CS:EIP, done and passed. The 486's TR3-TR5 reach the lines of its cache, as BIOSes
        test it (AMI WinBIOS 12/15/93, Award 3.04d): TR3 is a doubleword of the fill or read
        buffer, TR4 the tag, TR5 the set (bits 4-10), the entry or doubleword (bits 2-3) and
        the command (bits 0-1: 1 writes the line from the fill buffer, 2 reads it into the
        read buffer, 3 flushes). The others keep what is written. With cached_code the CPU sees
        a line it wrote this way at the address of its tag."""
        try:
            code = bytes(uc.mem_read(self._code_address(), 4))
        except UcError:
            return False
        prefix = int(code[0] == 0x66)
        op, kind, modrm = code[prefix : prefix + 3]
        if op != 0x0F or kind not in (0x24, 0x26) or modrm < 0xC0:
            return False
        tr, gpr = modrm >> 3 & 7, GENERAL_REGS[modrm & 7]
        regs, part = self.test_regs, self.test_regs[5] >> 2 & 3
        if kind == 0x24:
            uc.reg_write(gpr, self.cache_read[part] if tr == 3 else regs[tr])
        else:
            regs[tr] = uc.reg_read(gpr)
            if tr == 3:
                self.cache_fill[part] = regs[3]
            elif tr == 5:
                line = regs[5] >> 2 & 0x1FF
                if regs[5] & 3 == 1:
                    self.cache_lines[line] = (regs[4], list(self.cache_fill))
                    if self.cached_code and regs[4] & 0x400:  # (a valid line)
                        address = regs[4] & 0xFFFFF800 | regs[5] & 0x7F0
                        uc.mem_write(address, struct.pack("<4I", *self.cache_fill))
                        uc.ctl_remove_cache(address, address + 16)
                elif regs[5] & 3 == 2:
                    regs[4], data = self.cache_lines.get(line, (0, [0] * 4))
                    self.cache_read = list(data)
                elif regs[5] & 3 == 3:
                    self.cache_lines.clear()
        uc.reg_write(UC_X86_REG_EIP, uc.reg_read(UC_X86_REG_EIP) + 3 + prefix)
        return True

    def _umov(self, uc: Uc, pc: int, opcode: int) -> bool:
        """UMOV (0F 10-13), the undocumented MOV of the 386 and early 486 for main memory
        behind the ICE or SMM area; a plain MOV here. TriGem's and other PhoenixBIOS 4.03
        POSTs use it (bios-95-11-02, pci450-a); Unicorn takes it for SSE. Real mode, 16-bit
        addressing, no segment prefix: anything else stays an invalid instruction."""
        r = uc.reg_read
        if r(UC_X86_REG_CR0) & 1:
            return False
        modrm, *disp = bytes(uc.mem_read(pc + 2, 3))
        mod, reg, rm = modrm >> 6, modrm >> 3 & 7, modrm & 7
        bx, bp = r(UC_X86_REG_EBX) & 0xFFFF, r(UC_X86_REG_EBP) & 0xFFFF
        si, di = r(UC_X86_REG_ESI) & 0xFFFF, r(UC_X86_REG_EDI) & 0xFFFF
        length = 3 + (mod if mod else 2 if rm == 6 else 0)
        if not mod and rm == 6:
            offset = disp[0] | disp[1] << 8
        else:
            offset = (bx + si, bx + di, bp + si, bp + di, si, di, bp, bx)[rm]
            offset += (0, disp[0] - (disp[0] & 0x80) * 2, disp[0] | disp[1] << 8)[mod]
        seg = UC_X86_REG_SS if rm in (2, 3) or (rm == 6 and mod) else UC_X86_REG_DS
        address = (r(seg) << 4) + (offset & 0xFFFF)
        wide = opcode & 1
        if wide:
            target, shift, mask = UMOV_REGS[reg], 0, 0xFFFF
        else:
            target, shift, mask = UMOV_REGS[reg & 3], 8 if reg >= 4 else 0, 0xFF
        if opcode < 0x12:  # to memory
            value = r(target) >> shift & mask
            uc.mem_write(address, value.to_bytes(1 + wide, "little"))
        else:
            value = int.from_bytes(uc.mem_read(address, 1 + wide), "little")
            uc.reg_write(target, r(target) & ~(mask << shift) | value << shift)
        uc.reg_write(UC_X86_REG_EIP, r(UC_X86_REG_EIP) + length)
        return True

    def _int6_installed(self) -> bool:
        """Vector 6 points into the ROM's own code (not left at 0 or at a shared dummy IRET)."""
        off, seg = struct.unpack("<HH", self.uc.mem_read(0x18, 4))
        if (off, seg) in ((0, 0), (0x500, 0)):
            return False
        try:
            return self.uc.mem_read((seg << 4) + off, 1) != b"\xcf"
        except UcError:
            return False

    def _after_hlt(self) -> bool:
        """Emulation stopped right after a HLT instruction (Unicorn ends the run there).
        An F4 that is the displacement of an instruction ending there (mov di,[bp-0Ch]:
        8B 7E F4) is a slice that ended after it, not a HLT (ICS SB586P-V, PCI58PL); so is one
        that names a MOV's registers (mov dh,ah: 8A F4; v72en2d unpacking its logo)."""
        try:
            at = self._code_address()
            before = bytes(self.uc.mem_read(at - 4, 4))
        except UcError:
            return False
        if before[-1] != 0xF4 or 0x88 <= before[-2] <= 0x8B:
            return False
        for size in (3, 4):
            insn = next(self.disasm_detail.disasm(before[-size:], at - size), None)
            if (
                insn is not None
                and insn.size == size
                and insn.disp_size == 1
                and insn.disp_offset == size - 1
            ):
                return False
        return True

    def _code_address(self) -> int:
        """Linear address of CS:EIP (real mode, or protected mode through the GDT)."""
        uc = self.uc
        cs, eip = uc.reg_read(UC_X86_REG_CS), uc.reg_read(UC_X86_REG_EIP)
        if not uc.reg_read(UC_X86_REG_CR0) & 1:
            if self.cs_alias and cs == 0xF000:  # (the ROM at 4 GB after a reset)
                return self.cs_base + (eip & 0xFFFF)
            return (cs << 4) + (eip & 0xFFFF)
        _, gdt_base, gdt_limit, _ = uc.reg_read(UC_X86_REG_GDTR)
        d = uc.mem_read(gdt_base + (cs & ~7), 8) if (cs & ~7) + 7 <= gdt_limit else bytes(8)
        if cs & 4 or not cs & ~7 or not d[5] & 0x80:
            # no usable GDT entry: right after switching to protected mode CS still holds its
            # real-mode base until the next far jump
            return (cs << 4) + eip
        return (d[2] | d[3] << 8 | d[4] << 16 | d[7] << 24) + eip

    def _timer_irq(self) -> None:
        """A timer tick between two slices: channel 0 in mode 2/3 raises IRQ 0 periodically, in
        mode 0 once at the end of its count; the RTC raises IRQ 8 while its periodic
        interrupt is on."""
        if self.cmos[0x0B] & 0x40 and not self.rtc_pending:
            self.rtc_pending = True
            self._want_hook("irq0_hook")
        if not self.pit0_running:
            return
        if self.pit0_mode == 0:
            self.pit0_running = False
        self._raise_irq0()

    def _tick_wait(self) -> int:
        """The address of the loop the program is in, if it only looks at memory (or a register:
        486-v6-bios counts ticks in DL) with interrupts on and IRQ 0 or the clock's IRQ 8 let
        through ("sti / cmp byte [m],n / je $-7"): a wait for the interrupt's handler
        (Supermicro 370SSE+; 3388-1 tests both). Else 0."""
        uc = self.uc
        if (
            not uc.reg_read(UC_X86_REG_EFLAGS) & 0x200
            or uc.reg_read(UC_X86_REG_CR0) & 1
            or self.pic_mask & 1
            and (self.pic_mask & 4 or self.pic2_mask & 1 or not self.cmos[0x0B] & 0x40)
        ):
            return 0
        at = pc = self._code_address()
        looks, in_memory = False, False
        compared: set[str] = set()
        written: set[str] = set()
        for _ in range(28):  # from here to the jump back, and round to here again
            insn = next(self.disasm.disasm(bytes(uc.mem_read(at, 16)), at), None)
            if insn is None:
                return 0
            name = insn.mnemonic
            if name in ("cmp", "test"):
                looks, in_memory = True, in_memory or "[" in insn.op_str
                compared.update(_REGISTER.findall(insn.op_str))
            elif name in ("inc", "mov") and "[" not in insn.op_str:  # (counting meanwhile)
                written.update(_REGISTER.findall(insn.op_str.split(",")[0]) or "?")
            elif name.startswith("j") and insn.op_str.startswith("0x"):
                target = int(insn.op_str, 16)
                if pc - 24 <= target <= at and name != "jcxz":
                    at = target
                    if looks and target <= pc:
                        if written and (in_memory or "?" in written or written & compared):
                            return 0
                        return target
                    continue
            elif name not in ("sti", "nop", "pause"):
                return 0
            at += insn.size
        return 0

    def _raise_irq0(self) -> None:
        self.irq0_pending, self.refresh_toggles, self.pit0_short = True, 0, 0
        self._want_hook("irq0_hook")

    def _irq0(self, uc: Uc, address: int, size: int, generation: int) -> None:
        """Deliver a raised IRQ 0 (INT 08h) or RTC IRQ 8 (INT 70h) at the first instruction
        where the PIC lets it through and the CPU has interrupts enabled."""
        if generation != self.hook_generation["irq0_hook"]:
            # a retired hook stays until the run restarts; one that keeps firing for long
            # (DTK's POST runs on for minutes without a restart) is removed now
            self.stale_irq0 += 1
            if self.stale_irq0 == 5_000:
                self.wanted_hooks.add("no_hook")
                uc.emu_stop()
            return
        if self.pit0_short:
            self.pit0_short -= 1
            if not self.pit0_short:
                self.pit0_running, self.irq0_pending = False, True
        if self.irq0_rests and (
            self.pic_mask & 1
            or uc.reg_read(UC_X86_REG_CR0) & 1
            or not uc.reg_read(UC_X86_REG_EFLAGS) & 0x200
        ):
            # a long job without interrupts (ICL's POST unpacks its modules so): without this
            # hook, called for each instruction, until the next slice raises IRQ 0 again
            self.irq0_waits += 1
            if self.irq0_waits >= 1000:
                self.irq0_waits = 0
                self._park("irq0_hook")
            return
        if not uc.reg_read(UC_X86_REG_EFLAGS) & 0x200 or uc.reg_read(UC_X86_REG_CR0) & 1:
            return
        if self.irq0_pending and not self.pic_mask & 1:
            vector = 8
        elif self.rtc_pending and not self.pic_mask & 4 and not self.pic2_mask & 1:
            vector = 0x70
        elif self.fdc_pending and not self.pic_mask & 0x40 and self.fdc_dor & 0x08:
            vector = 0x0E
        else:
            if not (self.irq0_pending or self.rtc_pending or self.pit0_short):
                # only a masked IRQ 6 is left
                self._retire("irq0_hook")
            return
        cs = uc.reg_read(UC_X86_REG_CS)
        ip = (address - (cs << 4)) & 0xFFFFFFFF
        if ip > 0xFFFF:
            return
        uc.reg_write(UC_X86_REG_EIP, ip)  # the interrupt returns to this instruction
        if self._deliver(uc, vector):
            if vector == 8:
                # (counted from here too: an IRQ 0 raised while masked comes when unmasked,
                # and the next tick is a whole tick later, not at once)
                self.irq0_pending, self.refresh_toggles = False, 0
                self.irq0_ticks += 1
                # (an interrupt POST asked for with mode 0 shows in the PIC's registers, see
                # _in: Olivetti's timer test reads there which one has come)
                self.irq0_in_service = True
                self.irq0_nested = self.irq1_in_service or self.pit0_mode == 0
            elif vector == 0x0E:
                # (its interrupt after a reset: the controller is ready; tvd0509b's AMI looks
                # at the status once then, and called it a controller failure for ever)
                self.fdc_pending, self.fdc_waking = False, 0
            else:
                self.rtc_pending, self.rtc_flags = False, 0xC0  # IRQF + periodic flag
            if not (self.irq0_pending or self.rtc_pending or self.fdc_pending or self.pit0_short):
                self._retire("irq0_hook")

    def _go(self, begin: int) -> Screen:
        """Run up to max_instructions; with timer_irq in slices: between two slices (about one
        tick of the 18.2 Hz system timer on a 33 MHz CPU) the timer interrupt is raised."""
        uc = self.uc
        # one watchdog per run stops it when its time is up (Unicorn's own timeout starts a
        # thread for each emu_start, which is slow when a run is restarted often)
        time_up = threading.Event()

        def watchdog() -> None:
            time_up.set()
            uc.emu_stop()

        timer = threading.Timer(self.max_seconds, watchdog)
        timer.daemon = True
        timer.start()
        try:
            remaining, pc = self.max_instructions, begin
            wait_at, waited = 0, 0  # (see _tick_wait)
            while True:
                if self.rsm_pending or self.smi_pending and self.smm_outside is None:
                    self._smm_switch()
                    pc = self._code_address()
                # (slices also without the timer: a chunk that ends early with no flag - a
                # HLT, a double fault - is charged at most one slice, not the whole rest of
                # the budget)
                count = min(self.timer_slice, remaining)
                if waited >= TICK_WAIT_SLICES:
                    count = min(count, TICK_WAIT_SLICE)
                if time_up.is_set():
                    self.stopped_reason = self.stopped_reason or "time limit reached"
                    if (hits := time_limits_hit.get()) is not None:
                        hits.append(True)
                    break
                eip_back = None
                if uc.reg_read(UC_X86_REG_CR0) & 1:
                    # Unicorn sets EIP to the start address less CS * 16 even in protected
                    # mode: a run restarted there (a timer slice ending inside a memory test,
                    # Quadtel) must give the selector's "real-mode" address, not the linear one
                    eip = uc.reg_read(UC_X86_REG_EIP)
                    pc = (uc.reg_read(UC_X86_REG_CS) << 4) + eip
                    if eip > 0xFFFF:
                        # it writes only IP, so code above 64 KB would go on at EIP & FFFFh
                        # (Tyan's Phoenix 4.0 in the flash at 4 GB): a one-shot
                        # hook where it lands puts EIP back
                        low = self._code_address() - eip + (eip & 0xFFFF)
                        self.eip_restored = False
                        eip_back = uc.hook_add(UC_HOOK_CODE, self._eip_back, eip, low, low)
                        _flush_tb(uc)
                self.in_emulation = True
                self.refresh_cut = False
                self.io_bases.clear()
                try:
                    uc.emu_start(pc, 0xFFFFFFFF, count=count)
                finally:
                    self.in_emulation = False
                    if eip_back is not None:
                        uc.hook_del(eip_back)
                if time_up.is_set():
                    self.stopped_reason = self.stopped_reason or "time limit reached"
                    if (hits := time_limits_hit.get()) is not None:
                        hits.append(True)
                    break
                if self.cpu_reset_pending:
                    if self.shadow_before is not None:  # (the reset ended the shadowing)
                        self._apply_shadow()
                    self._cpu_reset()
                    remaining -= 1000
                    pc = 0xFFFF0
                    continue
                if self.smram_pending:
                    self.smram_pending = False
                    for at, before, _data in reversed(self.smram_early):
                        self.uc.mem_write(at, before)
                    self._swap_smram()
                    for at, _before, data in self.smram_early:
                        self.uc.mem_write(at, data)
                    self.smram_early = []
                    _flush_tb(self.uc)
                    if not self.stopped_reason:  # stopped only for this: go on from here
                        remaining -= 1000
                        pc = self._code_address()
                        continue
                if self.smram_d000_pending:
                    self.smram_d000_pending = False
                    view = bytes(self.uc.mem_read(0xD0000, 0x10000))
                    self.uc.mem_write(0xD0000, self.smram_hidden[0x10000:])
                    self.smram_hidden = self.smram_hidden[:0x10000] + view
                    self._protect()
                    _flush_tb(self.uc)
                    if not self.stopped_reason:  # stopped only for this: go on from here
                        remaining -= 1000
                        pc = self._code_address()
                        continue
                if self.gp_at is not None:
                    uc.reg_write(UC_X86_REG_EIP, self.gp_at)
                    self.gp_at = None
                    self.invalid6 += 1  # (counted with the invalid opcodes: no endless loop)
                    self._deliver_pm(uc, 13)
                    if not self.stopped_reason:
                        remaining -= 1000
                        pc = self._code_address()
                        continue
                if self.flush_pending:
                    self.flush_pending = False
                    if self.smi_ack_pending:
                        self.smi_ack_pending = False
                        memory = bytes(uc.mem_read(0, 0x100000))
                        for m in DELL_SMI_WAIT.finditer(memory):
                            uc.mem_write(m.start(1), b"\xeb")
                    _flush_tb(uc)
                    if not self.stopped_reason:  # stopped only for this: go on from here
                        remaining -= 1000
                        pc = self._code_address()
                        continue
                # (not while channel 0 is timing: its count would stand still, and a POST
                # that calibrates a delay against it searches for ever, J-Bond E450C-D)
                if not self.pit_active and not self.pit_used_in_slice and not self.pit0_timing:
                    self._retire("pit_hook")  # gate closed for a whole slice
                self.pit_used_in_slice = False
                self._remove_retired_hooks()
                if self.wanted_hooks:
                    for name in self.wanted_hooks:
                        self._add_hook(name)
                    self.wanted_hooks = set()
                    if not self.stopped_reason:  # stopped only for this: go on from here
                        remaining -= 1000
                        pc = self._code_address()
                        continue
                if self.shadow_before is not None or self.pam_off_pending:
                    fetched = self._unfetch()
                    if self.pam_off_pending:
                        self._apply_pam_off()
                    else:
                        self._apply_shadow()
                    self._prefetch(fetched)
                    if not self.stopped_reason:  # stopped only for this: go on from here
                        remaining -= 1000
                        pc = self._code_address()
                        continue
                if self.mem_writes:
                    for at, data in self.mem_writes:
                        self.uc.mem_write(at, data)
                    self.mem_writes = []
                    _flush_tb(self.uc)  # (a ROM bank switched in: see _eisa_shadow)
                    if not self.stopped_reason:
                        remaining -= 1000
                        pc = self._code_address()
                        continue
                if self.rsm_pending or self.smi_pending and self.smm_outside is None:
                    if not self.stopped_reason:  # stopped only for this: see above
                        remaining -= 1000
                        continue
                if not self.stopped_reason and self._test_register(uc):
                    # (after a double fault that a hook took over Unicorn just stops at an
                    # instruction it does not know: Award 3.04d, after its exception test)
                    remaining, pc = remaining - 100, self._code_address()
                    continue
                if self.refresh_cut:  # (charged about what it ran: a poll loop of 8 instructions)
                    count = min(count, 8 * REFRESH_PER_TICK)
                remaining -= count
                if self.stopped_reason:  # stopped by a hook (uc.emu_stop)
                    break
                if (
                    not self.timer_irq
                    and not uc.reg_read(UC_X86_REG_EFLAGS) & 0x200
                    and self._after_hlt()
                ):
                    # HLT with interrupts off: nothing comes. (Only a HLT ends a run early
                    # without a hook; runs in timer slices end anywhere.)
                    at = self._code_address()
                    if (
                        self.spin_resets < 2
                        and bytes(uc.mem_read(at - 6, 6)) == b"\xb9\xff\xff\xe2\xfe\xf4"
                    ):
                        # "mov cx,-1 / loop $ / hlt": the reset set off through a chipset
                        # register comes meanwhile (ser782, a CMOS byte notes it)
                        self.spin_resets += 1
                        self._cpu_reset()
                        remaining, pc = self.max_instructions, 0xFFFF0
                        continue
                    if self.multiplier_set == 1:
                        self.multiplier_set = 2
                        self._hard_reset()
                        self._apply_shadow()
                        self._cpu_reset()
                        remaining, pc = self.max_instructions, 0xFFFF0
                        continue
                    self.stopped_reason = "halted"
                    break
                if remaining <= 0 and self._waits_for_reset():
                    self.spin_resets += 1
                    self.spin_cmos = self._cmos_notes()
                    self._cpu_reset()  # (memory and CMOS kept: the flag that the clock is set)
                    remaining, pc = self.max_instructions, 0xFFFF0
                    continue
                if remaining <= 0:
                    self.stopped_reason = "instruction limit reached"
                    break
                at = self._code_address()
                if 3 <= at < 0xA0000 and uc.mem_read(at - 3, len(LONG_DELAY)) == LONG_DELAY:
                    uc.mem_write(at, b"\x90\x90")
                    _flush_tb(uc)
                if self.dell_server:
                    if uc.mem_read(at - 11, len(DELL_DELAY)) == DELL_DELAY:
                        uc.mem_write(at, b"\x90\x90")
                        _flush_tb(uc)
                    self._finish_clear(at)
                around = bytes(uc.mem_read(max(at - len(BEEP_WAIT) + 1, 0), 2 * len(BEEP_WAIT)))
                if BEEP_WAIT in around and uc.reg_read(UC_X86_REG_CX) > 1:
                    uc.reg_write(UC_X86_REG_CX, 1)
                if self.timer_irq:
                    self._timer_irq()
                elif loop := self._tick_wait():
                    waited = waited + 1 if loop == wait_at else 1
                    wait_at = loop
                    if waited >= TICK_WAIT_SLICES or loop in self.tick_waits:
                        waited = TICK_WAIT_SLICES
                        self.tick_waits.add(loop)
                        if self.cmos[0x0B] & 0x40:
                            self.rtc_pending = True
                        if not self.pic_mask & 1:
                            self.irq0_pending = True
                        self._want_hook("irq0_hook")
                else:
                    waited = 0
                pc = self._code_address()
        except Stop:
            self._remove_retired_hooks()
            if self.stopped_reason in ("waiting for a key", "polling the keyboard"):
                self.fire_timer()
        except UcError as e:
            cs_now, ip_now = uc.reg_read(UC_X86_REG_CS), uc.reg_read(UC_X86_REG_IP)
            self.stopped_reason = (
                self.stopped_reason or f"emulation error {e} at {cs_now:04X}:{ip_now:04X}"
            )
        except OSError as e:  # an access violation inside Unicorn itself (code running wild)
            self.stopped_reason = f"the emulator itself failed ({e}); the code had run off"
        finally:
            timer.cancel()
        return self.screen()

    def fire_timer(self, ticks: int = 40) -> None:
        """Let time pass while the program waits for a key: call the timer-tick handler
        (INT 1Ch) the program installed, as the hardware timer would 18.2 times a second.
        Setup programs use it to keep the clock on screen up to date."""
        uc = self.uc
        off, seg = struct.unpack("<HH", uc.mem_read(0x1C * 4, 4))
        if (off, seg) == (0x500, 0):
            return
        regs = [
            UC_X86_REG_AX,
            UC_X86_REG_BX,
            UC_X86_REG_CX,
            UC_X86_REG_DX,
            UC_X86_REG_SI,
            UC_X86_REG_DI,
            UC_X86_REG_BP,
            UC_X86_REG_SP,
            UC_X86_REG_CS,
            UC_X86_REG_DS,
            UC_X86_REG_ES,
            UC_X86_REG_SS,
            UC_X86_REG_IP,
            UC_X86_REG_EFLAGS,
        ]
        saved = {r: uc.reg_read(r) for r in regs}
        uc.mem_write(0x510, b"\xf4")  # return address of the simulated interrupt
        for _ in range(ticks):
            # what INT 08h does before calling INT 1Ch: count the tick in the BIOS data area
            count = struct.unpack("<I", uc.mem_read(0x46C, 4))[0] + 1
            uc.mem_write(0x46C, struct.pack("<I", count))
            for r, v in saved.items():
                uc.reg_write(r, v)
            ss, sp = saved[UC_X86_REG_SS], (saved[UC_X86_REG_SP] - 6) & 0xFFFF
            frame = struct.pack("<HHH", 0x510, 0, saved[UC_X86_REG_EFLAGS] & 0xFFFF)
            uc.mem_write((ss << 4) + sp, frame)
            uc.reg_write(UC_X86_REG_SP, sp)
            uc.reg_write(UC_X86_REG_CS, seg)
            try:
                uc.emu_start((seg << 4) + off, 0x510, count=200_000)
            except (Stop, UcError):
                break
        for r, v in saved.items():
            uc.reg_write(r, v)

    def _note_cleared_screen(self) -> None:
        if self.from_reset and self.post_screen is None and self.video_mode not in PLANAR_MODES:
            screen = self.screen()
            if screen.text().strip():
                self.cleared_screen = screen

    def _note_post_screen(self) -> None:
        """Keep the screen as the POST screen, if this is the first key POST takes."""
        if self.from_reset and self.post_screen is None:
            screen = self.screen()
            if screen.text().strip():
                self.post_screen = screen

    def on_mono_page(self) -> bool:
        """The program drew its screen in a monochrome card's memory, though mode 7 is not set:
        POST took the PC for one without a VGA card (INT 10h still pointed into F000)."""
        return (
            self.video_mode in (0, 1, 2, 3)
            and not _has_text(self.uc.mem_read(VRAM, COLS * ROWS * 2))
            and _has_text(self.uc.mem_read(MDA_VRAM, COLS * ROWS * 2))
        )

    def _font(self, block: int, h: int) -> bytes:
        """One of the 8 fonts in plane 2, as far as the program loaded it: a mode set leaves the
        ROM's there, which the emulator does not write (all 0)."""
        plane = bytes(self.uc.mem_read(FONT_PLANE + FONT_BLOCKS[block], 256 * 32))
        if not any(plane):
            return FONTS[h]
        font = b"".join(plane[c * 32 : c * 32 + h] for c in range(256))
        if self.fill_solid_font:
            return _solid_font_filled(font, h)
        if h not in FONTS or _letters_in_font(font, h):
            return font
        first = FONT_BLOCKS[block] >> 5
        loaded = {i - first for i in self.font_loaded}
        if loaded.isdisjoint(range(0x41, 0x5B)):
            # (some characters only: AMI's POST loads its logo and the Energy Star so)
            fonts = ((font if c in loaded else FONTS[h], c * h) for c in range(256))
            return b"".join(source[at : at + h] for source, at in fonts)
        return FONTS[h]  # (junk in the plane, the text is right: AT29C010A's Hi-Flex)

    def screen(self) -> Screen:
        if self.video_mode in PLANAR_MODES:
            return self._graphics_screen()
        if (picture := self.picture()) is not None:
            return _picture_screen(picture)
        raw = self.uc.mem_read(self._page_start(), COLS * ROWS * 2)
        if self.video_mode == 7 and not _has_text(raw):
            # (mode 7, monochrome: its page at B0000h - Gateway's AMIBIOS 6 on the 430TX,
            # 0AAES054, draws its setup there; the 286/386 BIOSes in mode 7 here write
            # B8000h, their colour card's page)
            mono = self.uc.mem_read(MDA_VRAM, COLS * ROWS * 2)
            raw = mono if _has_text(mono) else raw
        s = Screen()
        for i in range(COLS * ROWS):
            s.put(i % COLS, i // COLS, raw[2 * i], raw[2 * i + 1])
        h = s.char_height = self.char_height
        # the character map select register: bits 0, 1 and 4 the block of ordinary characters,
        # 2, 3 and 5 the one of those with attribute bit 3 (the bright ones)
        maps = self.vga_seq[3]
        normal, bright = maps & 3 | maps >> 2 & 4, maps >> 2 & 3 | maps >> 3 & 4
        s.font = self._font(normal, h)
        if bright != normal:
            s.bright_font = self._font(bright, h)
        s.palette = self._palette()
        if not any(any(c) for c in s.palette):  # DAC cleared by POST and never reloaded (a
            s.palette = [
                tuple(v * 255 // 63 for v in DEFAULT_DAC[p])  # real VGA BIOS would)
                for p in DEFAULT_PALETTE
            ]
        s.blink = self.blink
        return s
