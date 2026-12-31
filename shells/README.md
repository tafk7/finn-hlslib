<!--- Copyright (C) Advanced Micro Devices, Inc. SPDX-License-Identifier: MIT --->
# Shells

Block designs an integrator sources so that a design has a board to run on. They are
not kernels: they hold no RTL or HLS of their own, and they are built for a board
(a Vivado board part and its preset), not for a part.

## The minimal shell on Zynq UltraScale+ boards

`minimal_zynqmp.tcl` places what a block design on a Zynq UltraScale+ board (MPSoC,
Kria, RFSoC) starts from, and nothing more: the processor (`zynq_ultra_ps_e`, cell
`zynq_ps`) on the board's preset, the kernel clock `pl_clk0` at a requested rate, and
its reset (`proc_sys_reset`, cell `rst_kernel`).

    source shells/minimal_zynqmp.tcl
    set shell [minimal_zynqmp_create <board part> <MHz>]

Call it in a fresh top-level block design of a project created on the board's part
with the board part set. It adds the cells `zynq_ps` and `rst_kernel`, which must not
be in use. The rate is written as digits with an optional fraction, without a leading
zero (`100`, `99.5`; below 1 MHz, `0.5`). It returns a dict: `processor` (the
processor cell), `clock` (the kernel clock pin), `reset` (the kernel reset: active
low, synchronous to the kernel clock) and `delivered_hz` (the
rate the processor delivers for the request, in whole hertz). The processor's clock
dividers may deliver a rate that differs from the request by several percent on some
presets; the procedure returns the rate delivered and never substitutes another
request: the caller decides what to do with it.

The rate is set when a design is built, in the processor configuration the design
carries. The loader may set the rate when it loads the design; the shell programs no
clock itself.

The kernel reset is the processor's fabric reset `pl_resetn0`, synchronised to the
kernel clock by `rst_kernel`. Its `dcm_locked` input is tied high: the shell has no
clock lock signal to give it, and claims nothing of the reset's behaviour if the
clock loses lock.

The processor's AXI interfaces with the fabric are off, on every board alike: the
managers HPM0 FPD, HPM1 FPD and HPM0 LPD, and the subordinates HPC0, HPC1, HP0 to
HP3, LPD, ACP and ACE; so are the interrupt inputs `pl_ps_irq0` and `pl_ps_irq1`. Of
the fabric clocks only `pl_clk0` is on, with one fabric reset. Board presets differ
in which interfaces they switch on; with all of them off, the shell offers the same
interfaces on every board. A design switches on the interfaces it attaches to
(`CONFIG.PSU__USE__*`), sets their widths (each AXI interface's `DATA_WIDTH`
parameter; ACP and ACE are fixed at 128 bits; an interrupt input takes a number of
lines), clocks them and adds its own interconnects.

The board's preset is the starting point for the rest. For the requested rate to take
effect the shell switches the processor's manual clock mode off, which some presets
select (both Ultra96 boards'). In automatic mode Vivado works out the processor's
clocks from their requested rates and may change clocks other than the kernel clock:
on the Ultra96 boards, many of them, the memory controller's clock and the
DisplayPort's among them. The
validation below warns for each board where one differs from its preset. The rest is
as the preset makes it: the memory controller's parameters and the address range they
configure, the peripherals, and the pins they use, MIO or EMIO.

The shell claims no compatibility with any boot image. The processor configuration
a board booted with can differ from this one, in the interfaces, clocks and memory it
configures; whatever loads a design built on this shell must reconcile the
processor's configuration with the image the board booted.

The address range the processor configures for its memory is the board preset's, and
it can exceed the memory the board has. A design keeps its buffers and DMA windows
inside the memory the board has; the validation below warns for each board where the
two differ.

The procedure refuses, before it adds a cell, an empty board part, a project on
another board part, a part without a Zynq UltraScale+ processor and a rate that is
not a positive decimal; after adding the processor, a board part whose preset it
cannot show applied and a delivered rate that is not a positive whole number of
hertz. A refusal after the first cell leaves the design part-made: discard it. The
procedure names no IP version.

## Validation

The minimal shell on Zynq UltraScale+ boards was validated with Vivado 2024.2, 2025.2
and 2026.1 using `run_tests.sh bd` to build and validate block designs on all nine
boards below.
Implementation and contract checks were run with Vivado 2025.2 only:
`run_tests.sh impl` built bitstreams meeting timing on the three boards marked
for a bitstream, and the shell's contract checks passed.

`minimal_zynqmp.sbc` lists the boards the shell is validated on, each with its board
part and the memory the board has. Each runs as the test `minimal_zynqmp@<board>`:

| Board | Board part | Bitstream | Memory |
|-------|------------|-----------|--------|
| AUP-ZU3 (8 GB) | `realdigital.org:aup-zu3-8gb:part0:1.0` | | 8 GiB |
| Kria KV260 | `xilinx.com:kv260_som:part0:1.3` | yes | 4 GiB |
| RFSoC 2x2 | `xilinx.com:rfsoc2x2:part0:1.1` | | 4 GiB |
| RFSoC 4x2 | `realdigital.org:rfsoc4x2:part0:1.0` | yes | 4 GiB |
| Ultra96 | `avnet.com:ultra96v1:part0:1.2` | | 2 GiB |
| Ultra96-V2 | `avnet.com:ultra96v2:part0:1.2` | | 2 GiB |
| ZCU102 | `xilinx.com:zcu102:part0:3.3` | | 4 GiB |
| ZCU104 | `xilinx.com:zcu104:part0:1.1` | yes | 2 GiB |
| ZCU111 | `xilinx.com:zcu111:part0:1.4` | | 4 GiB |

    ./run_tests.sh bd                        # every board: validated block designs
    ./run_tests.sh bd minimal_zynqmp@zcu104  # one board
    ./run_tests.sh impl                      # the boards marked for a bitstream

`bd` makes two fresh block designs per board, calling the procedure at 100 MHz and at
125 MHz, and validates each. It then checks, as Vivado reads them back: every setting
the shell makes; the delivered rate against the clock pin, within 1 % of the request
and different between the two requests; that the returned clock is `pl_clk0` and the
returned reset `rst_kernel`'s active-low `peripheral_aresetn`, with the reset's
connections, polarity and unused inputs; the memory controller's parameters
(`PSU__DDRC__*`) the board's preset file sets, and the memory they configure against
the address range and the board's memory. It records the clock mode, the preset's and
the shell's, the memory controller's clock, and every other clock setting the preset
makes that reads back differently (the fabric clocks aside), and the processor's
interface and other pins with their widths. On Kria KV260, whose preset clocks
`pl_clk0` from a source near 1,000 MHz, a third design requests 150 MHz: it passes
when the procedure returns the rate it gets, more than 1 % from the request, without
an error. On AUP-ZU3 a third design switches on HPM0 FPD, which the board's preset
leaves off, and checks that of the settings the shell makes and the interface's
width, only those it sets have changed.

`impl` builds, on the boards marked for it, the shell at 100 MHz with a loop-back
through the library's DMA kernels (`hls/infra/dma_top.cpp`: `mem2stream_top` streams
64-bit words into `stream2mem_top`, both exported by Vitis HLS for the board's part):
HP0 FPD, switched on at 128 bits, takes both kernels' 64-bit memory managers through
one SmartConnect; HPM0 FPD, switched on at 128 bits, reaches both kernels' 32-bit
AXI-Lite control through another; everything runs on the kernel clock and reset. HPM0
FPD is one the boards' presets have on and the shell switches off; HP0 FPD, one they
leave off. It checks the same settings as the AUP-ZU3 design, that every clock and
reset input of the loop-back is on the kernel clock's and kernel reset's nets, and that
each kernel's memory manager maps every DDR segment HP0 offers, whole and at its
address. It is a structural test: it shows that the interfaces the shell leaves off can
be switched on, sized, bound and implemented to a bitstream that meets timing at the
delivered rate. It moves no data, and no test runs on a board.

Each test keeps its projects and `facts.json` in `build/shells/<release>/<mode>/<test>/`,
one directory per design; a design that attaches to the shell regenerates its
block design's products after attaching. A test holds a lock on its directory while it
runs: a second run of the same test is refused. A line starting `Error:` or `Fatal:`,
or Vivado ending with an error, fails a test. Lines starting `Warning:` fail nothing:
a board whose preset configures more memory than the board has prints one starting
`Warning: memory range`, and one whose clocks differ from its preset's one starting
`Warning: preset clocks`. The runner prints each test's `Warning:` lines, and a failed
test's `Error:` and `Fatal:` lines, with the test's name.

Each test needs the board's files and a Vivado installation (and Vitis HLS for
`impl`) whose licence covers the board's device; the library carries neither. The
files of ZCU102, ZCU104 and ZCU111 come with Vivado; name the board repositories holding
the others in `BOARD_REPO_PATHS` (colon-separated).

## The minimal shell on Zynq-7000 boards

`minimal_zynq7000.tcl` places the same on a Zynq-7000 board: the processor
(`processing_system7`, cell `zynq_ps`) on the board's preset, the kernel clock
`FCLK_CLK0`, and its reset (`rst_kernel`).

    source shells/minimal_zynq7000.tcl
    set shell [minimal_zynq7000_create <board part> <MHz>]

It is called and answers as `minimal_zynqmp_create` does. Three things differ.

**The kernel clock is never above the request.** It is the processor's I/O PLL, 1,000
MHz on the boards below, over a whole number. The procedure delivers the highest such
rate at or below the request: 150 MHz gives 142.857 MHz, 99 MHz gives 90.909 MHz.
Vivado answers a request with the rate nearest it, which can be above (100 MHz for 99);
the procedure then requests the next rate below in its place, since a caller cannot know
the PLL's rate before the call. `delivered_hz` is the PLL's rate over the two dividers.
Vivado's own figure of the clock (`CONFIG.FREQ_HZ`) is that rate in single precision, up
to some hertz off it: compare a rate with `delivered_hz`. Vivado itself refuses a request
above 250 MHz.

**The processor's own pins leave the design** on two external interfaces, `DDR` and
`FIXED_IO`, which the board's preset has the processor drive. They need no constraints.

**A preset is shown applied by what it changed.** This processor has no property that
says so. The procedure compares the memory controller's settings before and after, and
refuses where the preset changed none. That catches a board part with no preset; it does
not show that the preset is the board's.

The interfaces it switches off are the managers `M_AXI_GP0` and `M_AXI_GP1`, the
subordinates `S_AXI_GP0`, `S_AXI_GP1`, `S_AXI_ACP` and `S_AXI_HP0` to `S_AXI_HP3`, the
interrupt inputs from the fabric and the four DMA request interfaces. A design sizes
`S_AXI_HP0` to `S_AXI_HP3` at 32 or 64 bits (`CONFIG.PCW_S_AXI_HP<n>_DATA_WIDTH`); the
others have one width. The width of those four is a register that nothing in a bitstream
writes, and it is 64 bits after a reset: whatever loads a design with one at 32 bits must
write it.

The procedure refuses what its sibling does, a part without a Zynq-7000 processor among
it, and, after adding the processor, a kernel clock made of another PLL and a request
below what the dividers reach.

`minimal_zynq7000.sbc` lists the boards:

| Board | Board part | Bitstream | Memory |
|-------|------------|-----------|--------|
| Pynq-Z1 | `www.digilentinc.com:pynq-z1:part0:1.0` | yes | 512 MiB |
| Pynq-Z2 | `tul.com.tw:pynq-z2:part0:1.0` | yes | 512 MiB |

Vivado brings the files of neither. `run_tests.sh bd` and `run_tests.sh impl` were run
with Vivado 2025.2 only. The checks are those above, with `S_AXI_HP0` at 64 bits and
`M_AXI_GP0`, and two more: that `delivered_hz` is the PLL's rate over the dividers, and
the highest any two dividers give at or below the request; and that the memory starts at
1 MiB and ends where the preset has it, all of it inside what `S_AXI_HP0` offers. A third
design requests 150 MHz on Pynq-Z1, where Vivado's answer is below the request, and 160
MHz on Pynq-Z2, where it is above. Pynq-Z2's preset states three timings of its memory
(`T_RC`, `T_RCD`, `T_RP`) that Vivado works out itself from the memory's part number: a
line starting `Warning: preset memory` says so.

**Known limit: Vivado warns of the memory's skew on both boards.** Their presets state
negative delays from the memory's data strobes to its clock
(`PCW_UIPARAM_DDR_DQS_TO_CLK_DELAY_<n>`: of byte lanes 2 and 3 on Pynq-Z1, of all four on
Pynq-Z2), and Vivado answers each with a critical warning that the memory's interface
might fail. Both boards' memory is 16 bits wide, lanes 0 and 1: on Pynq-Z2 the warning is
of lanes in use. The values are the board vendors', and the shell leaves them as they
are. The validation neither repeats these warnings nor tests the memory on a board; with
`KEEP_LOG=1` the runner keeps Vivado's log, which has them.
