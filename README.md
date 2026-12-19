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
| `hls/` | HLS kernels (C++), `hbc.tcl` build system, `run_tests.sh` |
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
| &lt;kernel&gt;.xdc | Physical constraints |

### HLS file naming

| File | Designation |
|------|-------------|
| &lt;kernel&gt;.hpp | Templated kernel implementation |
| &lt;kernel&gt;_top.hpp | Kernel top-level parametrization with the settings used for testing |
| &lt;kernel&gt;_top.cpp | Kernel top-level implementation |
| &lt;kernel&gt;_tb.cpp | Testbench |
| &lt;kernel&gt;.hbc | Test recipe and configurations |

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
./run_tests.sh facts infra/fifo_axi     # the top's facts file held to XSim and Vivado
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

#### Facts of a canonical top

A canonical top that tools instantiate states, in `<top>.facts` beside its `.abc`, what an
instantiator relies on and the HDL states only to a tool: each parameter it may bind, every pin,
the cases at which the tools elaborate it, and the width mismatches inside it that are intended.
Builds do not read it.

The file has the `.abc`'s commands, read by a parser of the reader's own. A command ends at a
newline outside braces (`\` before the newline continues it), its words are separated by blanks
outside braces, and `#` starts a comment where a command starts. A braced word loses its outer
braces and keeps everything inside verbatim; braces balance inside it, and a `"` is an ordinary
character. A list (`-values`, `-dims`, `-omit`, ...) is split the same way, a braced item unbraced
once. A case's values and its `-widths` are name and braced-value pairs, `{DEPTH {16} RAM_STYLE
{"block"}}`. Every value is a SystemVerilog literal as it stands in a parameter override, `16`,
`8'hff`, `1.5`, `"block"`, `'{1, 2}`, `'{'{1.0, 2.0}}`: quotes stay part of it, so an untyped
parameter's `"1"` and `1` differ, and a value or extent with blanks is braced whole.

| Command | States |
|---------|--------|
| `param <NAME> <type> [<options>]` | A parameter an instantiator may bind (a localparam is not stated), of type `{int unsigned}`, `int`, `bit`, `logic`, `shortreal`, `string` or `untyped` (declared without one). `-packed {<extent> ...}`, `-dims {<extent> ...}`: a vector's packed and an array's unpacked extents, each a number, a parameter or an expression the tools evaluate. `-default`: the top gives it a default. `-values {<v> ...}`, `-min <n>`, `-max <n>`: the values it accepts, where fewer than its type holds; `-synthesis {<v> ...}`: those synthesis accepts, where fewer still (a simulation-only value). `-tied {<NAME> ...} -alone {<v>}`: the top's own check ties it to those parameters and refuses it moved alone to `<v>`. `-opens file\|prefix -missing ignored\|refused`: the value is the name, or the beginning of the names, of files the top opens when elaborated, and the top elaborates without a missing one or refuses it. |
| `clock <pin>` | A clock: a 1-bit input |
| `reset <pin> [-clock <pin>]` | A reset: a 1-bit input, active low as `ap_rst_n`, synchronous to its clock |
| `stream <prefix> receiver\|transmitter [-with {tlast tkeep}] [-clock <pin>]` | An AXI stream: `<prefix>_tdata` and `_tvalid` (inputs of a receiver, outputs of a transmitter) and `_tready` (the other way), with `_tlast` (1 bit) and `_tkeep` (a bit per byte of `tdata`) in `tdata`'s direction |
| `axilite [-prefix <prefix>] [-absent {<SIGNAL> ...}] [-clock <pin>]` | An AXI-Lite subordinate: the specification's 19 signals after `s_axilite_` (or `<prefix>_`), with their directions and fixed widths (`*VALID`, `*READY` 1, `*PROT` 3, `*RESP` 2, `WSTRB` a bit per byte of `WDATA`), less those `-absent` names |
| `aximm <name> [-prefix <prefix>] [-read\|-write] [-absent {<SIGNAL> ...}] [-clock <pin>]` | An AXI4 manager after `m_axi_<name>_` (or `<prefix>_`): its read channels, its write channels, or both, with the signals the library's managers carry (`ID`, `ADDR`, `LEN` 8, `SIZE` 3, `BURST` 2, `LOCK` 1, `CACHE` 4, `PROT` 3, `VALID`, `READY` on `AW` and `AR`; `DATA`, `STRB`, `LAST`, `VALID`, `READY` on `W`; `ID`, `RESP` 2, `VALID`, `READY` on `B`; `ID`, `DATA`, `RESP`, `LAST`, `VALID`, `READY` on `R`), less those `-absent` names |
| `pin <name> in\|out [-clock <pin>] [-tie {<v>}]` | A side-band pin, the clock it is synchronous to and, for an input, the value an unused one is tied to |
| `case <name> {<NAME> {<v>} ...} [<options>]` | Values at which the tools elaborate the top, every parameter without a default among them. `-from <case>` starts from an earlier case's values, views, part, `-generate` and options; `-omit {<NAME> ...}` drops values. `-views {synthesis simulation}` (both by default), `-part <part>` (the library's default part otherwise), `-widths {<pin> {<bits>} ...}`, pin widths the case expects, `-generate {<command>}`, below, and `-options {<name> ...}`, the options of the top's closure the case takes (`{}`: none), which a top whose closure declares options requires of each case, given or inherited by `-from`. A case the tools must refuse states why: `-refused <NAME>`, by the top's own check in messages naming the parameter, or `-lacks {<unit> ...}`, for want of those units, each named; `-tools {xsim vivado}` (both by default) the tools that must refuse it, each in each of the case's views it elaborates (Vivado the synthesis view alone). `-from` does not carry a refusal |
| `mismatch <module> <port> {<file>:<line> ...} <reason>` | A connection inside the top to `<module>`'s `<port>` whose ends differ in width, at those sites, intended for the reason given |

Every pin of the top belongs to one line. A `-clock` (`ap_clk` where a line names none) names a
pin a `clock` line declares. A top without a `clock` line is clockless, as a combinational one
is: its `stream` and `pin` lines name no clock, and it has no `reset`, `axilite` or `aximm` line
and no `-clock`.

A case's `-generate {<command>}` runs before its elaborations as an `.abc`'s `generate` runs:
`@python@` stands for the caller's Python, `@src@` for the top's directory, `@gen@` for the
case's own directory, where the command runs, and `ABC_GENERICS` holds the case's values. The
`*.sv` and `*.vhdl` files it writes join the case's sources ahead of the top's; other files are
data a value names under `@gen@` (a file the top refuses to miss).

`abc_reader.facts("<group>/<top>")` returns them. The reader refuses a build directive in a
facts file, a facts directive in an `.abc`, a facts file that contradicts itself (a case the
tools accept outside a stated domain, a case without a parameter that has no default, a
`-clock` no `clock` line declares, a reset or a bus in a clockless top; a case refused both by
`-refused` and `-lacks`, by a parameter not stated, with `-widths`, or with `-tools` but no
refusal or only Vivado in the simulation view; a file of refused cases only), and malformed
text (braces that do not balance, a value without its braces, an option without its `-`), each
naming the file and line.

`./run_tests.sh facts <group>/<top>` (every top with a facts file, without a target) holds the
file to the tools, both ways: the runner runs `rtl/abc_facts.py` in `build/rtl/`, and each tool
runs in a process of its own. Each case is elaborated in each of its views from the sources the
reader selects under the case's options (the synthesis view leaves the simulation-only ones out),
with the files its `-generate` wrote ahead of them: XSim analyses a view's sources once per
selection and per case that generates sources, each in a directory of its own, and, per case,
lists the pins and parameters of an instance in a wrapper of its own and reads, in a one-step
simulation, what the listing does not state exactly (a bit or logic array's elements, which it
lists in decimal, one by one in binary); in the synthesis view, Vivado's RTL
elaboration reads a reference design, then each case, each in a process of its own. Each claim
that a tool must refuse something is probed by an elaboration of its own, from the first case
read, with that case's generated files and every option of the view (but a `-missing refused`
parameter, below, which starts from the first synthesis case that names a file, with that case's
generated files). A probe that moves a parameter, or leaves it to its default, binds each array
the case gives whose `-dims` name it `'{default: '0}` (a shortreal one `'{default: 0.0}`), which
the tools shape to its extents at the probe's values: the case's value has the case's extents,
which the tools refuse before the top's own check is reached.
A probe moves a binding, so an option it lacks never refuses it; but it takes no
other case's generated files, so a unit only another case generates is missing from it, as is,
in synthesis, a simulation-only module. A refusal shows a domain or a tie only where the top's
own check makes it: Vivado's `$error` or `$fatal` at elaboration (`Synth 8-6058`), XSim's at
elaboration (`XSIM 43-4462`, `VRFC 10-8279`) or an `Error:`, `Fatal:` or `Failure:` line at the
one-step simulation; or, for `-synthesis`, where synthesis lacks only the top's simulation-only
units, as a build's does. A unit missing otherwise (`Synth 8-439`, `8-5826`, `VRFC 10-2063`,
`10-2987`) or an analysis that failed is incomplete evidence, and any other refusal is no check of
the top: each fails the check, naming the probe and the tool's line. The checks:

- every pin the tools list belongs to a line, and every pin a line expands to is listed, with
  its direction and the protocol's width; each `-widths` holds; a tie fits its pin; Vivado reads
  the pins XSim reads;
- every parameter stated is one of the top with the stated type and extents, each case's values
  read back element by element, and Vivado reads the values XSim reads, an array in as many bits
  as XSim's extents hold; every other constant the tools list is a
  localparam (overriding it is refused); omitting a parameter without `-default` is refused, and
  omitting one with it is accepted;
- a value outside `-values`, `-min`, `-max` is refused in each view, outside `-synthesis` by
  synthesis, and a `-tied` parameter moved alone by the top's own check in simulation (a top
  refuses a simulation-only value by a check under `` `ifdef SYNTHESIS ``, a macro Vivado's
  synthesis defines and XSim does not);
- every file a design could not open (`Synth 8-4445`, `8-3302`) is named by the value of an
  `-opens` parameter; a `-missing ignored` one has a case showing it, a `-missing refused` one is
  refused without its file, by a message naming it, probed from the first synthesis case that
  names a file;
- a width mismatch (`Synth 8-689`) at a case's binding to the top fails, one inside it unless a
  `mismatch` names its module, port and site, and each `mismatch` is shown by some case; any other
  critical warning or error in a case's design fails;
- each case the tools must refuse is elaborated by each of its tools in each of its views, from
  the sources its selection takes (XSim's work library of the selection holds only the units
  they declare) with its generated files, and simulated a step by XSim, and is refused for its
  reason and no other: by the top's own check, each of whose messages names the `-refused`
  parameter, no unit missing; or for want of exactly the `-lacks` units, no check of the top
  refusing it. A unit a case lacks is declared by the closure's sources under every option and
  by none its selection takes. A withheld option is stated so: the binding of a case that takes
  the option, `-options` without it, `-lacks` its unit.

The check prints one `Error:` line per contradicted fact, an `abc: facts` line for each reading
and probe with its outcome, and last a line naming the part, the pins and parameters compared,
the readings, cases and probes, and the facts contradicted. It keeps them in `facts.log`, every
reading in `readings.json` and every tool's transcript in `logs/`, under
`build/rtl/<group>/<top>.facts/`. A tool that cannot start or passes its deadline leaves the
check incomplete: it exits non-zero, saying why. `python3 rtl/abc_facts_test.py` tests the check
without the tools.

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

### Shells: the SBC flow

`shells/` holds block designs an integrator sources for a board, the minimal shell of
Zynq UltraScale+ boards among them, and their validation: `shells/run_tests.sh` runs
Vivado on `sbc.tcl` per board of an `.sbc` file, a validated block design (`bd`) or a
bitstream (`impl`). Results are kept by release, mode and test in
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

Install the pre-commit hooks (whitespace, EOF, shellcheck, ruff, the `abc_reader.py` and
`abc_facts.py` tests) once:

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
