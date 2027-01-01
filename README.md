<!--- Copyright (C) Advanced Micro Devices, Inc. SPDX-License-Identifier: MIT --->
# FinnLib

The consolidated kernel library used by the [FINN](https://github.com/Xilinx/finn) compiler,
serving both HLS and RTL implementations from one source.

It brings together what used to live in two places, FINN's `finn-rtllib` (RTL) and
[finn-hlslib](https://github.com/Xilinx/finn-hlslib) (HLS), with one organization and one build
and test infrastructure.

## Goals

- **One operator library for RTL and HLS.** An operator is found in the same group under `rtl/`
  and `hls/`; implementations of the same function sit side by side.
- **A library of its own.** The kernels are tested, versioned and documented independently of the
  compiler. FINN consumes a pinned revision; any other flow can use the kernels directly.
- **Every kernel tested in isolation.** Each RTL module declares its dependencies and its
  testbenches in an `.abc` file, each HLS kernel its test recipe in an `.hbc` file, so a kernel's
  sources and tests are found, built and run the same way everywhere.
- **Kernels that behave like hardware.** HLS kernels are free-running classes (state in members,
  reset through their `rst` member) operating on `tensor<>` beats, so that they model their RTL
  counterparts closely and compose without hidden state.

## Structure

Kernels are organized into themed groups shared across `rtl/` and `hls/`:

| Group | Scope | RTL | HLS |
|-------|-------|-----|-----|
| **linalg/** | Dot products and their compositions | `dotp` (lane-sliced DSP48E1/E2/DSP58 core), `dotp_8sx9_dsp58`, `dotp_axi`, `dotprod` (pad → input generation → dot product), `dotp_weights_tile` | `dotp` (dense and depthwise), `mac` |
| **nonlin/** | Activation, normalization, quantization, pooling, selection | `thresholding`, `requant`, `requantf` (float), `layernorm`, `softmaxf`, `pwpolyf` (piecewise polynomials) | `thresholding`, `requant`, `layernorm`, `softmax`, `pool`, `topk` |
| **arith/** | Arithmetic primitives, type conversion, reduction trees | compressor trees (`compressor`, `add_multi_comp`, `compress_dotp`, with their schedule generators), `binopf`/`binopi`, `eltwise`, `fmaf`, `accuf`, `rsqrtf`, `int_to_fp32` | `eltwise` |
| **infra/** | FIFOs, memories, streaming utilities, AXI, DMA | `fifo` (shift, LUTRAM, BRAM, URAM by depth), `fifo_gauge`, `skid`, `delay_line`, `stream_tap`, `axilite`, `memstream`, weight loading (`dynamic_load`, `fetch_weights`), DMA engines (`cdma_*`), multi-layer offload control, stitching support (`axi_info`, `clk2x_domain`, `sim_ctrl`) | `dma`, `dup`, `checksum`, `last_marker` |
| **shape/** | Spatial manipulation, padding, cropping, access pattern generation | `input_gen` (loop-nest-driven sliding windows with banked taps), `window`, `colbuf_window`, `pad`, `crop`, `vpc`/`dwc_axi` (width conversion), `where` | `input_gen`, `window`, `pad`, `crop`, `concat`, `split`, `dwc`, `upsample`, `lookup` |

Each group is a flat directory with all artifacts of its kernels. The shared HLS headers sit
directly in `hls/`: `tensor<>` and its views, bipolar and bit-image types, and the utilities every
kernel uses (including the `FINN_RESET` macro for releases before Vitis HLS 2025.2).

| Dir | Contents |
|-----|----------|
| `rtl/` | RTL kernels (SystemVerilog, VHDL), `abc.tcl` build system, `abc_reader.py`, `run_tests.sh` |
| `hls/` | HLS kernels (C++), `hbc.tcl` build system, `hbc_reader.py`, `run_tests.sh` |
| `scripts/` | Shared test runner infrastructure |
| `shells/` | Block designs an integrator sources for a board (the minimal shell), `sbc.tcl` build system, `run_tests.sh` |
| `rules/` | Coding rules for the SystemVerilog, C++ and HLS sources |
| `build/` | Build trees of the test runners (not tracked) |

### RTL file naming

| File | Designation |
|------|-------------|
| &lt;kernel&gt;.sv | Kernel implementation |
| &lt;kernel&gt;_axi.sv | Canonical AXI top (see below) |
| &lt;kernel&gt;_top.sv | Top-level parametrization for synthesis validation |
| &lt;kernel&gt;_tb.sv | Testbench |
| &lt;kernel&gt;.abc | Build configuration: dependencies, testbench, top, test configurations |
| &lt;kernel&gt;.interface | What an instantiator of a canonical top relies on (see below) |
| &lt;kernel&gt;.cases | The cases at which the tools hold that interface (see below) |
| &lt;kernel&gt;.xdc | Physical constraints |

### HLS file naming

| File | Designation |
|------|-------------|
| &lt;kernel&gt;.hpp | Templated kernel implementation |
| &lt;kernel&gt;_top.hpp | Kernel top-level parametrization with the settings used for testing |
| &lt;kernel&gt;_top.cpp | Kernel top-level implementation |
| &lt;kernel&gt;_tb.cpp | Testbench |
| &lt;kernel&gt;.hbc | Test recipe and configurations |
| &lt;kernel&gt;.interface | What an instantiator relies on and the header does not state (see below) |
| &lt;kernel&gt;.cases | The uses at which the compiler and Vitis HLS hold it (see below) |

## Canonical AXI tops

Every kernel a tool instantiates on its own (the FINN compiler, through generated Verilog
wrappers) offers a canonical AXI top: a SystemVerilog module the wrapper instantiates with its
generics and connects port by port by name. Its ports are only:

- `ap_clk`, optionally `ap_clk2x`, and `ap_rst_n` (active low); the top converts them to the
  core's `clk`/`rst` where needed;
- AXI-Stream inputs `s_axis_<name>_tdata`, `_tvalid`, `_tready` and outputs
  `m_axis_<name>_tdata`, `_tvalid`, `_tready`, with `_tlast`/`_tkeep` where the kernel uses them.
  `tdata` carries the kernel's logical width; the wrapper pads it to whole bytes;
- AXI-Lite `s_axilite_<SIGNAL>` and AXI4 masters `m_axi_<name>_<SIGNAL>`, with the signal names
  of the AXI specification in upper case (`s_axilite_AWADDR`, `m_axi_weights_ARLEN`);
- side-band signals (FINN's `ap_none`) only where a kernel needs one, named by their meaning and
  listed in the header (`base_address`, `done`, `count`, `maxcount`).

Streams are named by their role: `input`, `output`, `weights`, `in0`/`in1` for symmetric operands,
`cond`/`x`/`y`, `idx`, `tap`, `set`, ... The header comment states the mapping from FINN's
interfaces (`in<i>_V`, `out<i>_V`, ...). All configuration is parameters with types (SV
`parameter type`, arrays and `shortreal` included: the generated core is SystemVerilog), and so is
any simulation variant (`FORCE_BEHAVIORAL`, `GAUGE`) and any former `` `define`` switch
(`EN_MLO`, `HAS_BASE_ADDRESS`). A top whose name `<module>_axi` is taken by a non-canonical
module takes another clear name (`memstream_axi_ap`).

The canonical tops of the modules FINN instantiates:

| Kernel | Canonical top | Streams | Notes |
|--------|---------------|---------|-------|
| `infra/axilite_stream` | `infra/axilite_stream_axi` | `m_axis_req`, `s_axis_rsp` | byte-aligned stream widths (core) |
| `shape/crop` | `shape/crop_axi` | `s_axis_input`, `m_axis_output` | |
| `linalg/dotprod` | `linalg/dotprod` | `s_axis_input`, `s_axis_weights`, `m_axis_output` | `ap_clk2x`; byte-aligned widths |
| `shape/dwc_axi` | `shape/dwc_axi` | `s_axis`, `m_axis` | unnamed; byte-aligned widths |
| `infra/dynamic_load` | `infra/dynamic_load_axi` | `s_axis_input`, `m_axis_output` | with the tile split (`WSIMD`) |
| `arith/eltwise` | `arith/eltwise_axi` | `s_axis_in0`, `s_axis_in1`, `m_axis_output` | |
| `infra/fetch_weights` | `infra/fetch_weights_axi` | `m_axi_weights`, `s_axis_idx`, `m_axis_output` | with vpc; `EN_MLO`, `HAS_BASE_ADDRESS`; side-band `base_address`, `done` |
| `infra/fifo`, `infra/fifo_gauge` | `infra/fifo_axi` | `s_axis_input`, `m_axis_output` | `GAUGE`; side-band `count`, `maxcount` |
| `shape/input_gen` | `shape/input_gen_axi` | `s_axis_input`, `m_axis_output` | |
| `infra/lastmarker_axi` | `infra/lastmarker_axi` | `s_axis`, `m_axis` (+ `tlast`) | unnamed; byte-aligned widths |
| `nonlin/layernorm` | `nonlin/layernorm_axi` | `s_axis_input`, `m_axis_output` | |
| `infra/memstream_axi` | `infra/memstream_axi_ap` | `s_axis_set`, `m_axis_output` | `ap_clk2x`; byte-aligned widths (core) |
| `infra/address_config` | `infra/address_config_axi` | | `s_axilite`; side-band `base_address` |
| `infra/loop_control` | `infra/loop_control_axi` | `m_axi_intermediate_frame`, `m_axis_core_in`, `m_axis_core_in_fw_idx`, `s_axis_core_out`, `s_axis_core_out_fw_idx`, `s_axis_input`, `m_axis_output` | `HAS_BASE_ADDRESS`; side-band `base_address` |
| `shape/pad` | `shape/pad_axi` | `s_axis_input`, `m_axis_output` | |
| `infra/passthru_axi` | `infra/passthru_axi` | `s_axis`, `m_axis` | unnamed; no clock |
| `nonlin/pwpolyf` | `nonlin/pwpolyf_axi` | `s_axis_input`, `m_axis_output` | coefficient table as the generic `COEFFS` |
| `nonlin/requant(f)_axi` | `nonlin/requant(f)_axi` | `s_axis`, `m_axis` | unnamed; byte-aligned widths |
| `nonlin/requant(f)_axi_decoupled` | `nonlin/requant(f)_axi_decoupled` | `s_axis`, `s_params`, `m_axis` | unnamed, `s_params_t*`; byte-aligned widths |
| `nonlin/softmaxf` | `nonlin/softmaxf_axi` | `s_axis_input`, `m_axis_output` | with int_to_fp32 lanes unless `FP32_PASSTHROUGH` |
| `infra/stream_tap` | `infra/stream_tap_axi` | `s_axis_input`, `m_axis_output`, `m_axis_tap` | `TAP_WIDTH` zero-extends the tap; defaults to `DATA_WIDTH` |
| `nonlin/thresholding_axi` | `nonlin/thresholding_axi` | `s_axis_set`, `s_axis`, `m_axis` | unnamed data streams; byte-aligned widths |
| `shape/where` | `shape/where_axi` | `s_axis_cond`, `s_axis_x`, `s_axis_y`, `m_axis_output` | |

The modules that were AXI tops before the convention keep their ports; the notes list where
they deviate from it (unnamed streams `s_axis`/`m_axis`, `s_params` without `axis`, byte-aligned
`tdata`). A new top only renames ports, converts the reset and, where FINN's templates held logic
of their own, composes it (dynamic_load, fetch_weights, fifo, loop_control, softmaxf). Each new
top has a testbench: the thin ones run in lockstep with their core (`<top>_tb`, same random
stimulus, every output compared every cycle), the composed ones against a reference model.

## Using the library from FINN

FINN declares the library as its resource `finnlib`, pinned to a commit: the HLS headers are on its
include path (`-I <finnlib>/hls`), and its RTL backends take a kernel's ordered source list from the
library's `.abc` files through `rtl/abc_reader.py`. FINN generates a thin wrapper per layer that
instantiates a kernel's canonical AXI top with the layer's parameters. To work on a kernel and its
FINN backend together, point FINN at a checkout with `FINN_RESOURCES_FINNLIB=/path/to/finnlib`.

Other tools can do the same: `rtl/abc_reader.py files <group>/<module>` prints a module's sources,
its dependencies' first.

### The dot products' accumulator width

`dotprod` and `dotp_axi` pass ACCU_WIDTH to the dot-product core unchanged. A result is exact when,
read as two's complement or as unsigned, ACCU_WIDTH bits hold its sum and the sum over each subset
of its products; on the lane-sliced core `dotp`, this must hold for every output packed into the
same DSP slices. ACCU_WIDTH may be narrower than one product of the operand types, as an
accumulator sized to the range of fixed weights is. Outside that bound no bits of a result are
promised, and on `dotp` an output that exceeds it can corrupt the other outputs of its slices.
`dotp` also needs `rst` held for at least `dotp_depth(SIMD)` cycles with `en` high; its header
states both.

## Build and test

Both flows run their tests in parallel and report a summary; a test is a module or kernel, or one
of its named configurations (`<module>@<config>`). The tests are maintained for Vivado and Vitis
2024.2 and 2026.1. Both flows build in the one `build/` tree, so run one release at a time in a
checkout.

### RTL: the ABC flow

Each module has an `.abc` file declaring its dependencies and capabilities. `rtl/run_tests.sh`
discovers the `.abc` files, creates a Vivado project for each via `abc.tcl` and runs the requested
flow in parallel (up to `MAX_WORKERS=6`). Vivado runs in `build/rtl/` at the repository root; the
projects go to `build/rtl/<group>/<module>[@<config>].vivado/`, kept logs (`KEEP_LOG=1`) beside them.

```bash
./run_tests.sh sim linalg/dotp          # behavioral simulation, every configuration
./run_tests.sh sim linalg/dotp@dsp58    # one configuration
./run_tests.sh postsim linalg/dotp      # netlist simulation after synthesis
./run_tests.sh synth linalg/dotp        # synthesis
./run_tests.sh impl linalg/dotp         # place & route
./run_tests.sh sim linalg               # the test targets of a group
./run_tests.sh sim                      # all test targets, sim mode
./run_tests.sh files infra/fifo_axi     # the project's files, no simulation or synthesis
./run_tests.sh interface infra/fifo_axi # the top's interface held to XSim and Vivado
```

The `files` mode takes every module: it builds the project as the other modes do, with its
imports, configuration and generators, and lists its files in the log (kept with `KEEP_LOG=1`),
a line per file in Tcl list form: `ABC_FILE <path> <FILE_TYPE>`, Vivado's file type
(`SystemVerilog`, `Verilog`, `{VHDL 2019}`), then `simulation` for a simulation-only file. A
file whose type is not the one the read that added it gives (`read_sv`, `read_v`, `read_vhdl`)
is an error.

A test fails on a non-zero Vivado exit code or any line starting with `Error:` or
`Fatal:` (`$error`/`$fatal` in a testbench). In `impl` mode, the implementation run
must have sourced each implementation constraint the `read_xdc` lines read, for a cell
of its scope or for the whole design: Vivado skips a constraint whose scope names no
module of the design with only a critical warning.

ABC file directives (processed as Tcl by `abc.tcl`):

| Directive | Purpose |
|-----------|---------|
| `import <dep> ...` | Recursively source dependency `.abc` files (deduplicating). `@group/mod` anchors at `rtl/`; bare names resolve relative to the importer. `:` pops the preceding path as a prefix. |
| `import -option <name> <dep> ...` | An option: the dependencies serve only the instances that select `<name>` (an identifier, global over a closure; several lines may name it). A build takes every option; an instantiator names its selection to the reader. A qualifier whose dependencies resolve to no module is an error. |
| `read_sv <file> ...` | Add SystemVerilog sources to the project |
| `read_v <file> ...` | Add plain Verilog sources to the project (`read_verilog` without `-sv`) |
| `read_vhdl <file> ...` | Add VHDL sources to the project (read as VHDL-2019) |
| `read_xdc [synth\|impl] [-top \| -ref <module>] <file>` | Add XDC constraints (defaults: `-unmanaged -ref $ref`). `-top` scopes them to the whole design, `-ref <module>` to the named module instead of the reading one. `--` bypasses to Vivado's own semantics. |
| `view simulation` | Before the module's reads: its sources serve simulation only (`USED_IN simulation`), as a simulation model does. A module without it serves both. |
| `component <dir> <vlnv>` | A packaged IP: `<dir>` holds an IP-XACT `component.xml` of the VLNV, which an integrator instantiates from its IP repositories. The project takes `<dir>` as an IP repository; a VLNV its catalog lacks is an error. |
| `procedures <file> ...` | Tcl files of procedures with which an integrator builds the module's surroundings (a block design). A build checks each exists and sources none; `procedures` without a file is an error. |
| `opens beside\|listed <file> ...` | The module's sources `<file>` open data files by name when elaborated; a bare name is found beside the source (`beside`, VHDL file I/O) or among the synthesis sources (`listed`, `$readmem`). It changes no build; each `<file>` must be one the module reads. |
| `setup_tb <module> [<deps>]` | Register the testbench for `sim` mode (and `postsim`) |
| `setup_netlist_tb <module> [<deps>]` | Register a testbench of the synthesized netlist, for `postsim` mode only |
| `setup_top <module>` | Register the top module for `synth`/`impl`/`postsim` modes (reads `<module>.sv` unless already read) |
| `config <name> {G=v ...} [-top {G=v ...}] [-part <part>]` | A named test configuration: the testbench's generics, the synthesis top's generics and a part. Each configuration runs as its own test `<module>@<name>`. |
| `part <part>` | The module's default part |
| `generate <command>` | A generator of the top-level module, run before the build in the directory of the generated files. Tokens: `@src@` the module's directory, `@gen@` the generated files' directory, `@python@` the caller's Python. `ABC_GENERICS` holds the configuration's testbench generics. Generated `*.sv` and `*.vhdl` files join the project; data files are passed through `@gen@` in generics. |
| `sim_option xvlog\|xelab\|xsim <opts>` | Extra options of one simulator step (the project flow already elaborates with `-relax`) |
| `require_result` | The testbench must print a line `RESULT PASS` (any `RESULT FAIL` line fails a test regardless) |

Only the top-level module's `setup_*`, `config`, `part`, `sim_option` and `require_result`
take effect. Part precedence: target `:<part>`, then configuration, then `part`, then
`xcvc1902-vsva2197-2MP-e-S`.

`abc_reader.py` reads the same files without Vivado: `abc_reader.py files <group>/<module>`
lists a module's sources, its dependencies' first, as `abc.tcl` adds them. Tools that build IPs
from the library (the FINN compiler) use it for their file lists. In Python, `sources()` returns
each file as a `Source`: its path and kind (`sv`, `verilog`, `vhdl2019`, `xdc`, as `read_sv`,
`read_v`, `read_vhdl` and `read_xdc` read it), and for a constraint the
steps it serves (`steps`) and the module it is scoped to (`ref`: the reading module, the one
`-ref` names, or `None` under `-top`); a source of a `view simulation` module is
`simulation_only`. `sources(module, view="synthesis")` and
`abc_reader.py files --view synthesis <group>/<module>` leave those out. `components(module)`
returns the packaged IPs of a module and its imports as (directory, VLNV). A source named by
`opens` carries `opens`, `beside` or `listed`. The reader refuses `read_xdc --`, whose arguments
are Vivado's, naming the file and line.

The reader takes every option, as a build does, unless its caller names a selection:
`sources(module, view, options)` with `options=()` takes none, `("compressor",)` the one named,
and `abc_reader.py files --options <name>,... <group>/<module>` the same (`--options ''`: none).
The default lists everything a module may need; an instantiator names its selection, empty for an
instance that selects none. An import under an option not taken is skipped, so a later plain
import of the same module reads it there. Each name of a selection must be reached, on an
`import -option` line of a module the selection reads; any other is refused by name.
`options(module)` and `abc_reader.py options <group>/<module>` list the options of a closure in
the order first declared, and `selection(module, options)` the names a selection takes, in that
order. `components()` takes the same selection, and so does `procedures(module)` (`abc_reader.py
procedures <group>/<module>`), which returns the procedure files of a closure, dependencies'
first (a module's after those of everything it imports, wherever its `procedures` line stands),
each once; the reader refuses `procedures` without a file and a file that does not exist. A
selection is checked before it is read: a string is no selection. The command line prints the
reader's own refusals alone, each naming the file and line or the module at fault, and any other
error with its traceback. `python3 rtl/abc_reader_test.py` tests the reader, without Vivado.

#### Interface of a canonical top

A canonical top that tools instantiate states, in `<top>.interface` beside its `.abc`, what an
instantiator relies on and the HDL states only to a tool: each parameter it may bind and the
values it accepts, every pin, the guards of its closure the format cannot state, and how long it
must be held in reset. Builds do not read it; FINN reads it as the library's contract.

`<top>.cases` beside it states what that interface is held to, as the top's testbench states its
tests: the cases at which the tools elaborate the top, ties between its parameters at named
values, and the width mismatches inside it that are intended. The check alone reads it
(`./run_tests.sh interface`, below).

Both files have the `.abc`'s commands, read by a parser of the reader's own. A command ends at a
newline outside braces (`\` before the newline continues it), its words are separated by blanks
outside braces, and `#` starts a comment where a command starts. A braced word loses its outer
braces and keeps everything inside verbatim; braces balance inside it, and a `"` is an ordinary
character. A list (`-values`, `-dims`, `-omit`, ...) is split the same way, a braced item unbraced
once. A case's values and its `-widths` are name and braced-value pairs, `{DEPTH {16} RAM_STYLE
{"block"}}`. Every value is a SystemVerilog literal as it stands in a parameter override, `16`,
`8'hff`, `1.5`, `"block"`, `'{1, 2}`, `'{'{1.0, 2.0}}`: quotes stay part of it, so an untyped
parameter's `"1"` and `1` differ, and a value or extent with blanks is braced whole.

The commands of `<top>.interface`:

| Command | States |
|---------|--------|
| `param <NAME> <type> [<options>]` | A parameter an instantiator may bind (a localparam is not stated), of type `{int unsigned}`, `int`, `bit`, `logic`, `shortreal`, `string` or `untyped` (declared without one). `-packed {<extent> ...}`, `-dims {<extent> ...}`: a vector's packed and an array's unpacked extents, each a number, a parameter or an expression the tools evaluate. `-default`: the top gives it a default. The values it accepts, where fewer than its type holds: `-values {<v> ...}`; `-min <n>` and `-max <n>`, an integral scalar's bounds, either braced with a scope where one tool or the generator alone refuses beyond it (`-min {3 simulation}`, below); `-pow2`, the powers of two within `-min` (else 1) and `-max`; `-synthesis {<v> ...}`, those synthesis accepts, where fewer still (a simulation-only value). `-opens file\|prefix -missing ignored\|refused`: the value is the name, or the beginning of the names, of files the top opens when elaborated, and the top elaborates without a missing one or refuses it. |
| `clock <pin>` | A clock: a 1-bit input |
| `reset <pin> [-clock <pin>] [-active low\|high]` | A reset: a 1-bit input, active low (as `ap_rst_n`) unless `-active high`, synchronous to its clock |
| `stream <prefix> receiver\|transmitter [-pins {<signal> <pin> ...}] [-with {tlast tkeep}] [-clock <pin>]` | An AXI stream: `<prefix>_tdata` and `_tvalid` (inputs of a receiver, outputs of a transmitter) and `_tready` (the other way), with `_tlast` (1 bit) and `_tkeep` (a bit per byte of `tdata`) in `tdata`'s direction; `-pins` names the pin of each signal where they are not so named (`-pins {tdata idat tvalid ivld tready irdy}`), every signal of the stream once |
| `axilite [-prefix <prefix>] [-absent {<SIGNAL> ...}] [-clock <pin>]` | An AXI-Lite subordinate: the specification's 19 signals after `s_axilite_` (or `<prefix>_`), with their directions and fixed widths (`*VALID`, `*READY` 1, `*PROT` 3, `*RESP` 2, `WSTRB` a bit per byte of `WDATA`), less those `-absent` names |
| `aximm <name> [-prefix <prefix>] [-read\|-write] [-absent {<SIGNAL> ...}] [-clock <pin>]` | An AXI4 manager after `m_axi_<name>_` (or `<prefix>_`): its read channels, its write channels, or both, with the signals the library's managers carry (`ID`, `ADDR`, `LEN` 8, `SIZE` 3, `BURST` 2, `LOCK` 1, `CACHE` 4, `PROT` 3, `VALID`, `READY` on `AW` and `AR`; `DATA`, `STRB`, `LAST`, `VALID`, `READY` on `W`; `ID`, `RESP` 2, `VALID`, `READY` on `B`; `ID`, `DATA`, `RESP`, `LAST`, `VALID`, `READY` on `R`), less those `-absent` names |
| `pin <name> in\|out [-clock <pin>] [-tie {<v>}]` | A side-band pin, the clock it is synchronous to and, for an input, the value an unused one is tied to |
| `unstated element\|relation {<NAME> ...} {<file>:<line> ...} <text>` | A guard of the top's closure the format cannot state (over an array's elements, or a relation between parameters, such as divisibility or order), the parameters it bears on, the lines that enforce it and what it requires |
| `reset_edges <n> -known measured\|read\|library {<why>}` | How long the top must be held in reset: the least number of rising edges in a row of its clock that must see its reset active before what it holds is what it holds after any longer reset. How the number is known: by simulating the module held for as many, by reading its source against them, or from the source's own statement. It names no pin, so a top without a reset may state it |
| `reset_edges -rule <script>.py {<why>}` | The same where the number depends on the binding: the script beside the file whose function `reset_edges(binding)`, given the binding's values by name, returns the number, how it is known and why, or refuses the binding with a `ValueError` |

The commands of `<top>.cases`:

| Command | States |
|---------|--------|
| `case <name> {<NAME> {<v>} ...} [<options>]` | Values at which the tools elaborate the top, every parameter without a default among them. `-from <case>` starts from an earlier case's values, views, part, `-generate` and options; `-omit {<NAME> ...}` drops values. `-views {synthesis simulation}` (both by default), `-part <part>` (the library's default part otherwise), `-widths {<pin> {<bits>} ...}`, pin widths the case expects, `-generate {<command>}`, below, and `-options {<name> ...}`, the options of the top's closure the case takes (`{}`: none), which a top whose closure declares options requires of each case, given or inherited by `-from`. A case the tools must refuse is one change from the accepted case `-from` names, refused by each tool of `-tools {xsim vivado}` (both by default) in each of its views (Vivado the synthesis view alone): `-refused`, one parameter moved, its value braced with a scope where one tool or the generator alone refuses it (`{FABRIC_DEPTH {3 generator}}`, below), and with `-mentions <NAME>` each refusal's message mentions the parameter; or `-lacks {<unit> ...}`, the parent's values with `-options` withholding an option, refused for want of exactly those units. `-from` does not carry a refusal |
| `tie <NAME> {<v>} -with {<NAME> {<v>} ...} [-from <case>]` | At the case `-from` names (the first case otherwise), the top accepts `NAME` at `<v>` with the partners at theirs, refuses it there alone, and, with two partners or more, refuses each partner left at the case's value: the relation between them, witnessed at one tuple. Every value differs from the case's and lies in its parameter's stated domain; `{<v> <scope>}` scopes the refusals (below) |
| `mismatch <module> <port> {<file>:<line> ...} <reason>` | A connection inside the top to `<module>`'s `<port>` whose ends differ in width, at those sites, intended for the reason given |

Every pin of the top belongs to one line. The lines also state what an instantiator gives an input
nothing drives, which `abc_reader.unused(interface)` returns by pin: a `pin` its `-tie`; an unused
receiver's `tdata`, `tvalid`, `tlast` and `tkeep` 0, an unused transmitter's `tready` 1; and every
input of an unconnected bus 0, but its write strobe all ones. A clock, a reset and a `pin` without
`-tie` have none.

`abc_reader.reset_edges("<group>/<top>", binding)` answers how long the top must be held in reset at
a binding, for either form: `edges`, `known` and `why`. It refuses a top whose interface states no
such line, and a rule's binding that is none of the top's. A packaged IP (an `.abc` whose
`component` is the top itself) has its parameters and pins in its component file: its interface
file, where it has one, holds a `reset_edges` line with a number and nothing else, and it has no
cases.

A `-clock` (`ap_clk` where a line names none) names a pin a `clock` line declares. A top without
a `clock` line is declared clockless, as a combinational one is: its `stream` and `pin` lines name
no clock, and it has no `reset`, `axilite` or `aximm` line and no `-clock`.

A case's `-generate {<command>}` runs before each elaboration of the case's binding, as an
`.abc`'s `generate` runs: `@python@` stands for the caller's Python, `@src@` for the top's
directory, `@gen@` for the directory of its own the command runs in, and `ABC_GENERICS` holds the
binding elaborated, so a point that moves a parameter generates its own files. The `*.sv` and
`*.vhdl` files it writes join the sources ahead of the top's; other files are data a value names
under `@gen@`. A command that refuses the binding it is given prints a line
`ABC_GENERATE_REFUSED: <why>` and exits non-zero: the point's outcome is *preparation refused*.
No tool ran there, so it is no tool's refusal: it witnesses a refused side only where the side is
scoped to the generator (below), never `-mentions`, and an accepted case whose generator refuses
it is contradicted. Any other failure decides nothing. A data file whose last line is `record
<binding>` (a strict index, as `compressor_sched.write_cache` and `compressor_dotp.write_dotp_cache`
write it) records the binding it was generated for, in the form `abc_reader.binding_record` gives
(the binding's values that hold no string, decoded and sorted by name). Every product of a point is
validated, by its own record of the point's binding or by a recording index that names it: a file
that records another binding, or that neither records one nor is named by a recording index,
leaves the point incomplete.

**Scoped refusals.** A refused side names who refuses beyond the stated value where not every tool
does, by one word braced after the value it moves: on a bound (`-min {3 simulation}`), on a tie's
own value (`tie FABRIC_BIPOLAR {1 generator} -with {...}`: its alone and single omissions), on a
refused case's moved value. `simulation`: XSim refuses (a VHDL assertion, which Vivado's RTL
elaboration does not report); Vivado's outcome there is recorded as observed, deciding nothing.
`generator`: the case's `-generate` refuses the binding before any tool runs, beside a control it
prepared and the tools accepted; the side is generator-enforced, with no claim about the RTL. A
point the generator prepared and the tools accepted contradicts it; one the tools refused leaves
it incomplete (the RTL refuses it: state it unscoped). The accepted sides take no scope, and for an
instantiator the bound holds either way: `-min {3 simulation}` is `-min 3`.

`abc_reader.interface("<group>/<top>")` returns the interface and
`abc_reader.cases("<group>/<top>")` the cases, which it holds to the interface. The reader refuses a
directive that belongs in another of the top's files, naming that file, and an interface or cases
that contradict themselves or each other (a top that declares no pin; a view of the top without a
case the tools accept; a case the tools accept outside a stated domain, a case without a parameter
that has no default, a `-clock` no `clock` line declares, a reset or a bus in a clockless top, two
lines declaring one pin; a bound or a member its type cannot hold, as `-min -1` on an unsigned
parameter, and an empty `-values {}`; a refused case that is not one change from an accepted parent,
`-mentions` without `-refused` or naming a parameter not stated, or beside a generator scope,
`-lacks` that moves a value or selects no proper subset of its parent's options; a tie whose value
is not its parameter's type, equals its case's or moves a parameter outside its stated domain; a
scope after any other value; an `unstated` line naming a parameter not stated), and malformed text
(braces that do not balance, a value without its braces, an option without its `-`, a based literal
whose digits its base does not have or whose value its width does not hold, as `1'b2` or `2'd4`),
each naming the file and line. A based literal keeps its width and signedness: `4'shf` is -1.

`./run_tests.sh interface <group>/<top>` (every top with an interface file, without a target) holds
the interface to the tools at its cases: the runner runs `rtl/abc_interface.py` in `build/rtl/`,
each tool in a process of its own. **The check witnesses statements; it does not prove domains.**
Each side of each statement (the lower and the upper bound of a domain, each member of a set, a tie
together and alone) has one status:

- **witnessed**: every elaboration the side requires exists and bears it out;
- **contradicted**: an elaboration's outcome is the opposite of the side's while its control,
  the anchor case normalised as the point is, is accepted;
- **incomplete**: the run could not decide (an elaboration missing, a timeout, an abort, an
  error not on the check's list of design errors, a control not accepted, a pair that differs in
  more than the statement);
- **unverified**: stated wiring the tools do not check (which pins form a stream and which signal
  each carries, the clock a pin, a stream or a bus is synchronous to, the ties of an unused one) and
  how long the top must be held in reset (a rule's answer at each accepted case; a case it refuses
  is contradicted), resting on the interface read against the source;
- **unstated**: a guard the interface lists as one the format cannot state, an RTL guard at a line
  of the closure or a generator constraint at a line of a case's `-generate` script;
- **not claimed**: a side the interface does not state; **type limit**: a set that covers its type,
  with no value outside it.

A run passes when no side is contradicted, both files are read and the check completes; a side
unverified on one release is not witnessed over several. An incomplete side does not fail the run:
the run could not decide it, which is no evidence against the interface. It is counted and listed,
and an instantiator reads it as not stated, relying on nothing the run left undecided; `--strict`
makes it fail the run too, for an interface that is to have none. So `-min 2 -max 4` witnessed means
2 and 4 were accepted and 1 and 5 refused, each beside an accepted control: nothing about 3. A
witnessed refusal shows the tuple was refused at its point, not which check refused it: the report
says "refused at", and a case that needs the check named states `-mentions`. A bound's endpoint is
always elaborated; where its outsider lies beyond the type (`-min 0` on an unsigned parameter), the
side says nothing lies there.

**Outcomes.** Each elaboration is typed from the tools' texts: *accepted* (it completed with no
error, no critical warning no line accounts for, and read back the values it was bound to),
*refused* (every error a design error on the check's list, `DESIGN_ERRORS`, which grows only by a
reviewed change with a transcript that shows the new id rejecting HDL, or one that follows such an
error and counts only beside it, `CONSEQUENTIAL`: a module whose elaboration failed, and Vivado's
unresolved conditions and types in what the failure left), *missing units* (every error a unit not
found: `Synth 8-439`, `8-5826`, `VRFC 10-2063`, `10-2987`), *preparation refused* (above) or
*incomplete* (anything else: a capacity or licence error, an abort, a crash, a signal, a design
error beside a missing unit or a critical warning no line accounts for, a unit line whose unit is
not named, an error in a phase before elaboration). An ordinary display line is never a refusal: at
XSim's step, an event is an `Error: `, `Fatal: ` or `Failure: ` line (a SystemVerilog `$error` or
`$fatal`, a VHDL assertion of severity `error` or `failure`) immediately followed by XSim's report
line naming a file of the closure; a VHDL `failure` ends the step. Vivado's RTL elaboration reports
no VHDL assertion, and neither tool reports the assertions of a function evaluated at elaboration (a
constant's initial value), so a check written so refuses in XSim alone, or nowhere.

**The evidence record.** A verdict is drawn only from a complete record of its point: the cell's
own tool ran there (XSim's `xelab`, Vivado), every phase's exit status is known with no signal and
no deadline, every error and critical-warning line of every phase is typed, an acceptance read
every bound parameter back equal in that tool (XSim's listing and step, Vivado's cell property at
the point's own extents: a property absent or an extent not known is not equality), and every
generated product is validated. A witness lacking a part is incomplete, the part named in the
report and kept in `statements.json`. A side's required tools and views come from the statement,
before any anchor is chosen: a domain requires XSim in simulation and Vivado in synthesis; a
required cell no case can anchor leaves the side incomplete, as does a side with no point.

**Points.** Every elaboration binds every stated parameter explicitly at its anchor case's
values; a statement moves only its own. An array whose extents name a moved parameter is bound
`'{default: <its first element>}` in the witness and its control alike. Each point runs its case's
`-generate` with its own binding. XSim analyses a view's sources once per selection and set of
generated sources and, per point, elaborates a wrapper holding the top once as `dut` (`xelab
--debug typical`), lists its pins and parameters and runs a step that reads what the listing does
not state exactly and prints the marker `ABC_INTERFACE_STEP`; Vivado's RTL elaboration reads a
reference design with no parameters, then each point in a process of its own (a reference that
fails leaves every Vivado reading incomplete). XSim witnesses in simulation, Vivado in synthesis.

**The sides.** A domain bound is witnessed accepted at its value and refused one beyond it in
each cell, from the first accepted case that binds the value (else the first case); each `-values`
member accepted and values outside the set, within its type (a vector's of its width), refused;
`-pow2` each power accepted up to `-max` (or the greatest a case binds) and the value one above
each refused; `-synthesis` at a tuple of a case that elaborates in both views, Vivado accepting
every member and refusing each value excluded (a design's refusal, or the want of the closure's
simulation-only units alone) while XSim in simulation accepts it. A reading (a case's pins and
parameters, a declaration, a pin shape) is compared only where its elaboration's record is
complete; one not read leaves the sides it stands on incomplete, apart from a mismatch measured. A parameter without `-default` omitted is refused for want of a value
(`VRFC 10-3617`); with it, omitted it is accepted; every other constant the tools list is a
localparam (overriding it is refused, `VRFC 10-2858`). A refusal-only case's parent normalised is
accepted and its one change refused; its `-mentions` is witnessed where an error event's payload
mentions the parameter as a whole identifier, contradicted where every payload was separated and
none does, and incomplete where one could not be separated (a release whose forms are not known,
`2024.2` and `2026.1` are) or an unformatted XSim string has an argument that may carry the name.
The payload is the message the severity task was given, separated from file names, locations and
the hierarchy: Vivado's `Synth 8-6058` after `Synth Error: `, XSim's `VRFC 10-8279` after
`$fatal : `, `XSIM 43-4462` after `$error : ` (the format string unformatted, `%m` dropped), the
step's events after `Error: `, `Fatal: ` or `Failure: `, every name rooted at the check's wrapper removed. A
`-lacks` case is the parent with and without the option at one binding: the parent accepted, the
case missing exactly the units named, nothing else failing; a unit missing that the case does not
name contradicts it, and fewer units than named leave it incomplete (one may not have been reached). A `-missing refused` parameter is
refused without its file, by Vivado naming it (`Synth 8-4445`, `8-3302`), from the first
synthesis case whose `-generate` writes the file it names, with and without only that file.

**Pins and wiring.** Each pin the tools list belongs to a line, and every pin a line expands to is
listed with its direction and the protocol's width; each `-widths` holds; Vivado reads the pins XSim
reads (the pin shape). Which pins form a stream, which signal each carries and the ties of an unused
one, and the clock each line is synchronous to, are unverified. A reset's level is attested where a
transmitter's valid shows it, the one output whose reset effect the interface states (a side-band
output may rightly be high in reset), by a bench in XSim built from the first simulation case's
reading (a case not read leaves the level incomplete): the reset asserted at its stated level for
four cycles and released; receivers valid with zero data and transmitters not ready until a
transmitter's valid rises, 64 cycles at most; the reset asserted again across two edges and held for
16, every valid to clear, and released, a valid to rise again within 64. A valid held through the
stated reset contradicts the level; no transmitter, or none whose valid rises, leaves it unverified.

**Clockless tops.** A top declared clockless is witnessed by a census of each synthesis case's
design in Vivado's RTL elaboration: every leaf cell a gate, an operator, a multiplexer, a bit
select or a constant (`RTL_GATE`, `RTL_OPERATOR`, `RTL_MUX`, `RTL_BSEL`, `GND`, `VCC`), no state
element (`RTL_REGISTER`,
`RTL_MEMORY`, a register primitive, a sequential cell) and no combinational loop through the
leaves' nets; a black box or an unclassified cell leaves it incomplete.

**Packaged IPs.** An interface of a `reset_edges` line alone takes no tool: the check reads the
reset interface and its active level from the IP's component file, reports them beside the line,
and is contradicted where the component has no reset interface. Its record names no release, so
`merge` joins none of them.

**Records.** The check prints one `Error:` line per side contradicted, one `Incomplete:` line per
side incomplete (an `Error:` line under `--strict`), an `abc: interface` line per elaboration and
per side, and last a line counting the sides by status. It keeps them in `interface.log`, every
reading in `readings.json`, every statement's sides with their witnesses, each witness's point
(tool, release, view, part, options, binding, generated products), outcome and control (a side the
readings decide, a case's readings, a declaration, a pin shape, names the readings it stands on), in
`statements.json`, and the unique elaborations with their tool invocations and the sides that read
each in `manifest.json`, with every tool's transcript in `logs/`, under
`build/rtl/<group>/<top>.interface/`. `statements.json` names the top, the digests of the interface,
of the cases and of the checker, the run (`ABC_INTERFACE_RUN` where set) and its release, says of
each statement which of the two files it stands in, and keeps each elaboration's evidence record.
`abc_interface.py merge <out.json> <statements.json> ...` joins runs of one top, interface, cases
and checker, each a distinct run of its own release, each side taking the worst of its statuses
(contradicted, then incomplete, then unverified, then the rest), so one release's pass never cancels
the other's refusal; it refuses records it cannot join, and always writes its output. The check
exits 1 where a side is contradicted, a file is refused or the check does not complete (a tool
cannot start, saying why), and 2 on a usage error; `merge` exits 1 where a merged side is
contradicted or the records cannot be joined. An incomplete side makes either exit 1 only under
`abc_interface.py check --strict` or `merge --strict`; each record keeps the rule it was judged
under (`strict`) and its verdict (`passed`). `./run_tests.sh interface` takes the check's exit
status, without `--strict`, as the test's, its `Incomplete:` lines in its output.
`python3 rtl/abc_interface_test.py` tests the check on tools that answer from a model
(`rtl/abc_interface_fake.py`), one test for each case a side's status must take.

The regression of `clk2x_domain`'s procedures runs as a standalone Vivado block-design test.
From the repository root, with Vivado on `PATH`:

```bash
mkdir -p build/clk2x_gate
(cd build/clk2x_gate && vivado -mode batch -source ../../rtl/infra/clk2x_gate_test.tcl)
```

It takes the procedure files from the reader (`abc_reader.py procedures infra/clk2x_domain`, in
`ABC_PYTHON`, else the first `python3` of 3.10 or later on `PATH`), sources them, and requires
`clk2x_gen_create` and `clk2x_gate` among them. It creates the clock generator from the reader's
`clk2x_domain` sources and checks its MMCM settings and family, checks 32-bit streams gated
through one and two hierarchy levels, each gate driven by the generator's clock and reset, and
refuses an unconnected hierarchy pin. Its last line, after every call, is `RESULT PASS` or
`RESULT FAIL`; a run without it did not complete. The command can be rerun in the same
directory; it replaces the test project.
This standalone regression is not run by `rtl/run_tests.sh` or the Jenkins CI job.

### HLS: the HBC flow

`hls/run_tests.sh` discovers the `.hbc` files and runs their tests in parallel (up to
`MAX_WORKERS=9`). Vitis HLS runs in `build/hls/` at the repository root; the projects go to
`build/hls/<group>/<kernel>[_<config>].hls/`, kept logs (`KEEP_LOG=1`) beside them.

```bash
vitis-run --mode hls --tcl linalg/dotp.hbc   # one module, all its configurations
./run_tests.sh                               # all modules
./run_tests.sh linalg/dotp@c3                # one configuration
KEEP_LOG=1 ./run_tests.sh linalg/dotp        # keep the logs
```

A test fails on a non-zero exit code of `vitis-run` or any line starting with `ERROR:`.

An `.hbc` file sources `hbc.tcl` and calls `run_test <kernel> ?options?` once per
configuration:

| Option | Default | Purpose |
|--------|---------|---------|
| `-config <name>` | | Named configuration with its own project; runs as test `<kernel>@<name>` |
| `-top <fn>` | `<kernel>_top` | Top function |
| `-src <files>` / `-tb <files>` | `<kernel>_top.cpp` / `<kernel>_tb.cpp` | Top and testbench sources |
| `-part <part>` / `-clock <ns>` | `xczu3eg-sbva484-1-i` / `5` | Target |
| `-std <std>` / `-cflags <flags>` | `c++14` / | Compiler flags, e.g. `-DCFG=3` |
| `-stages <list>` | `csim csynth cosim` | Stages to run |
| `-ii <n>` | | Require the synthesized top's interval to be `n` |
| `-cosim_from <release>` | | Skip cosim before this Vitis HLS release (free-running `ap_ctrl_none` tops cannot be co-simulated before 2025.2) |
| `-cosim_args`, `-directives`, `-export` | | `cosim_design` arguments, HLS configuration commands, IP export flow |

Kernels include each other relative to `hls/` (`#include "tensor.hpp"`,
`#include "shape/input_gen.hpp"`); `hbc.tcl` passes `-I hls`.

A stage that passes leaves a line in `build/hls/<group>/<kernel>[_<config>].passed`: the stage,
the Vitis HLS release and the digest of the sources it ran on.

#### Interface of an HLS kernel

A tool that writes C++ which instantiates a kernel (the FINN compiler) reads what the kernel
takes from two places. The header states its template's parameters with their order, kinds and
defaults, the overloads of `execute()` with their operands' types, and whether the class has the
state `rst`. `<header>.interface` beside it states what C++ does not: how the values of a parameter
pack group, which operands an overload reads from and writes to, what a reset clears, and the
values or types a use must give although they have a default. It repeats nothing the header
states, and is refused where it names what the header has not or leaves out what it has.

`<header>.cases` beside it states the uses at which the compiler and Vitis HLS hold that interface.

Both files have the `.abc`'s commands (see
[Interface of a canonical top](#interface-of-a-canonical-top) for their syntax). In
`<header>.interface` a `class` line begins a kernel, a `type` line a name a kernel takes; the lines
after it are its own.

| Command | States |
|---------|--------|
| `class <Name> {<what it is>}` | A kernel: a class of namespace `finn` with a public `execute()`; each one of the header has a line |
| `type <Name> {<what it is>}` | A type or an enumeration that a kernel takes as a parameter or an operand |
| `pack <P> ?-lead {<name> ...}? -each {<name> ...} ?-per <operand>? ?-require {{<a> >= <b>} ...}? {<what>}` | How the values of the parameter pack `P` group: one of each name of `-lead`, then any number of groups of the names of `-each`, one per stream of the operand pack `-per` names; `-require` bounds a group's values |
| `one_of <P> {<Name> ...} {<what>}` | The types that the type parameter `P` takes |
| `needs {<P> ...} {<why>}` | Parameters whose default no use can take |
| `initialized <member> {<what>}` | An object is defined with an aggregate initializer, which begins with this member |
| `reset {<what it clears>}`, `stateless {<why>}` | The class has `rst`, which `FINN_RESET` clears, or holds no state |
| `execute <name> ?-reads <ops>? ?-writes <ops>? ?-takes <ops>? ?-where {<op> {<type>} ...}? {<what>}` | An overload of `execute()` and what it does with each operand; `-where` tells it from one whose operands have the same names, by the types the header gives them |

In `<header>.cases` a `class` line names a kernel of the interface; the cases after it are its own.

| Command | States |
|---------|--------|
| `class <Name>` | The kernel the cases after it use |
| `case <name> -bind {<P> {<value>} ...} -calls <overload> {<op> {<type>} ...} ?-init {<text>}?` | A use the compiler accepts, and the overload it selects; every overload has one |
| `case <name> -from <case> <one change> -refused {<why>}` | A use the compiler refuses: an accepted case with one parameter (`-bind`), one operand (`-operands`) or its initializer changed |

`hls/hbc_reader.py` reads the header with both files. `kernel("Crop")` returns a kernel's
description, `specialization(kernel, values)` its type from values by the parameters' names, and
`overload(kernel, values, operands)` the overload that operands of given types select. Both refuse a
name the class has not, one missing, a value of another kind, a pack of another shape, and operands
that select no overload or two. A template default a type leaves out is the default it has; where
neither the headers nor the vendor's types state one, the operands are refused as the compiler's to
decide. A type the class computes (`typename F::output_t`) a scan of the header cannot tell: it is
left to the compiler. `included(header)` lists the headers of the library that one brings with it.
`python3 hls/hbc_reader.py` prints what every described kernel takes.

`./run_tests.sh interface <group>/<header>` (every header with an interface file, without a target)
holds the interface to the tools at its cases. Each case is compiled with the host compiler against
the Vitis HLS headers: an accepted one compiles and calls the overload it names, which the check
reads back from the object file; a refused one does not. For each overload Vitis HLS then
synthesizes a top whose arguments are the operands themselves, and the direction its report gives
each argument, and the one of each stream's `TDATA` port, are those the interface states.
`python3 hls/hbc_interface.py report build/hls/report` lists every overload with what witnesses it:
its compiled cases, its synthesized directions, and the simulations and resets of the tests that call
it, by the compiler's word (a co-simulation runs the top alone, a C simulation what its testbench
calls too), where a run of the same sources passed. What has no witness is printed as untested. The
reset of the RTL is witnessed by no test here, since a co-simulation cannot reset a top mid-stream.

### Shells: the SBC flow

`shells/` holds block designs an integrator sources for a board, the minimal shells of
Zynq UltraScale+ and Zynq-7000 boards among them, and their validation:
`shells/run_tests.sh` runs Vivado on `sbc.tcl` per board of an `.sbc` file, a validated
block design (`bd`) or a bitstream (`impl`). Results are kept by release, mode and test in
`build/shells/<release>/<mode>/<test>/`. See [`shells/README.md`](shells/README.md).

```bash
./run_tests.sh bd                        # every board: validated block designs
./run_tests.sh bd minimal_zynqmp@zcu104  # one board
./run_tests.sh impl                      # the boards marked for a bitstream
```

### Notes on tool releases

- Before 2025.1, Vitis HLS is run as `vitis_hls <x>.hbc` instead of `vitis-run --mode hls --tcl`.
- Vitis HLS cannot co-simulate free-running (`ap_ctrl_none`) dataflow tops before 2025.2;
  their tests declare `-cosim_from 2025.2` (dotp, window, input_gen, compose).
- `nonlin/thresholding_gen.py --n 15 --c 64 --pe 4` regenerates the checked-in thresholding
  test headers.
- `rtl/nonlin/pwpoly_coeffs.py` is the one source of the piecewise-polynomial coefficients
  (`pwpolyf`'s `COEFFS` generic, FINN's reference execution). `pwpoly_coeffs.py softmaxf-pkg`
  regenerates the checked-in `softmaxf_pkg.sv`, which the `softmaxf_axi` test checks;
  `python3 rtl/nonlin/pwpoly_coeffs_test.py` runs its unit checks.

## Developer setup

Install the pre-commit hooks (whitespace, EOF, shellcheck, ruff, the tests of `abc_reader.py`,
`abc_interface.py`, `hbc_reader.py` and `hbc_interface.py`) once:

```bash
pip install pre-commit && pre-commit install
```

## Contributing

The library follows the FINN project's contribution process: see FINN's
[CONTRIBUTING.md](https://github.com/Xilinx/finn/blob/main/CONTRIBUTING.md). Its coding rules
for SystemVerilog, C++ and HLS are in [`rules/`](rules/README.md); the rules common to all
sources and the Python rules are FINN's.

## Authors

See [AUTHORS.md](AUTHORS.md).

## License

MIT (SPDX-License-Identifier: MIT), see `LICENSE.txt`.
