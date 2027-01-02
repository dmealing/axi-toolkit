# axi-toolkit (Blood)

The Blood implementation of **axi-toolkit**, a peer of `python/`, `ts/`, and `rust/`. It
implements the same AXI contract and reads the repository's `conformance/` pack and
Python's TOON spec v4.4 fixtures in place (all 636 shared cases pass with zero overrides),
so a tool written in Blood prints the same bytes as its Python sister.

## Workspace layout

| Package / Module | What it is |
| --- | --- |
| `axi_toolkit` (`std` only) | Core library: `toon` (spec v4.4 + `ToonJs2` dialect), `errors`, `render.cli`, `render.prose`, `render.view`, `redact` (`Redactor` + `Boundary` service), `envconfig`, `cli`, and `proc`. |
| `axi_toolkit.http` (`http/` member) | Blocking HTTP client built on Blood's first-party `http` and `tls` packages (`package.lock` verified). Registers the bearer token with `redact.Boundary`, refuses plain `http://` (any scheme case) unless `allow_insecure()` is called, and maps every failure to `AxiError` with the closed `CODES` set. **TLS warning:** Blood's own release notes state that its pure-Blood crypto and TLS (`std.crypto`, `tls.Unaudited`) are unaudited and must not be used in production; real HTTPS tools should provide an audited TLS layer (such as `tls.awslc`) at `main`. This package never implements cryptography itself. |
| `examples/hello-axi` | Standalone example tool matching `rust/examples/hello_axi.rs`, compiled to a single binary (`hello-axi`) and verified byte-for-byte against Python. |

## Pinned toolchain and upgrading

Blood is pre-alpha and changes frequently. The workspace is pinned to **Blood `v0.0.30`**
in [`TOOLCHAIN`](TOOLCHAIN) alongside its published SHA-256 checksums and the fallback
LLVM/Clang `19.1.7` archive checksum.

`scripts/fetch-toolchain.sh` reads `TOOLCHAIN`, verifies SHA-256 before unpacking, and
unpacks into git-ignored `blood/.toolchain/` — nothing is installed system-wide, in
`$HOME`, or on `PATH`. If a Clang >= 18 is already on `PATH` (as on GitHub Actions
`ubuntu-latest`), it is reused; otherwise the checksummed LLVM 19.1.7 archive is unpacked
into `blood/.toolchain/`. `scripts/blood.sh` runs the pinned compiler with `--db` pointing
into `blood/.toolchain/store` and caches outside the checkout under `$DEV_SCRATCH` (or
`$TMPDIR`).

To move to a newer Blood release:

1. Update `BLOOD_VERSION` and the three `BLOOD_*_SHA256` entries in [`TOOLCHAIN`](TOOLCHAIN)
   from the new release's `SHA256SUMS.txt`.
2. Update `toolchain: "..."` in [`workspace.blood`](workspace.blood).
3. Run `./scripts/fetch-toolchain.sh`, then `./scripts/blood.sh pkg update` (first-party
   `.Blood` dependencies lock to the compiler's release tag).
4. If syntax changed, run `./scripts/blood.sh rewrite --to <new-version> --apply`.
5. Run `../scripts/ci-local.sh --only bloodlint --only bloodtest`.

## Building a tool

1. Declare the tool surface as an `axi_toolkit.cli.AppSpec` (`commands`, `globals`, flags,
   positionals, help).
2. Implement `axi_toolkit.cli.Handlers` as a Blood `layer` (allowing arbitrary `needs` such
   as `std.sys.Env` or `http.Client`).
3. Provide `axi_toolkit.redact.Boundary.Live` and your handlers layer in `main`, and pass
   `std.os.args()` to `axi_toolkit.cli.execute`.

See [`examples/hello-axi/src/main.blood`](examples/hello-axi/src/main.blood) for a complete
working tool. Build and test from `blood/`:

```sh
./scripts/blood.sh check
./scripts/blood.sh lint
./scripts/blood.sh test
./scripts/blood.sh build hello_axi.main -o /tmp/hello-axi
```

## What Blood made harder (honest notes on v0.0.30)

* **No standalone formatter:** Blood v0.0.30 provides `blood check` and `blood lint`, but
  no `blood fmt` command, so the `bloodlint` CI section runs check and lint without an
  automated format check.
* **Cache directory refused inside a git checkout:** `blood` rejects `BLOOD_CACHE_DIR`
  inside the repository (`choose a directory outside the checkout`) and ignores
  group-writable cache directories unless permissions are `0700`. Caches therefore live
  under `$DEV_SCRATCH` / `$TMPDIR` while the compiler, Clang, home, and `--db` store live
  inside `blood/.toolchain/`.
* **`blood pkg` rejects `--db`:** Passing the global `--db DIR` flag fails on `blood pkg`
  subcommands (`--db cannot be used with pkg because it does not open a store`), so the
  wrapper script must omit `--db` for `pkg`, `guide`, and metadata verbs.
* **Stored function pointers cannot capture and are not `Portable`:** Blood's `fn(T) -> R`
  cannot capture variables and does not implement `std.Portable`, so a `Mutex<Redactor>`
  inside a `shareable service` cannot store custom finder closures or function pointers
  (`trait_impl: no impl of Portable`). `redact.Pattern` therefore uses pure-data matchers
  (`Keyed` and `Header`) rather than Rust's `Box<dyn Fn>`.
* **No `i128`/`u128` primitive:** Formatting exact integral `f64` values up to `1e21` for
  TOON spec v4.4 (`2^63` -> `9223372036854775808`) requires bit-unpacking IEEE-754 fields
  via `std.f64.to_bits` and shifting in base-10^9 `u64` limbs. (Conversely, `std.json.Number`
  preserves raw JSON number text, so all 160/160 TOON v4.4 fixtures pass without Rust's
  `FLOAT_HELD_INTEGERS` override.)
* **Traits cannot carry `needs`:** Capability-bearing callbacks (`Handlers`) cannot be a
  trait as in Rust; they must be modeled as a Blood `service` with a `layer` per tool.
* **Verbose ownership boundaries around slices and tuples:** Returning borrowed `str` slices
  through tuples or `opt ?? ""` triggers `view_escapes`, and moving out of a `mut` struct
  field in `for ... in move` requires `std.mem.take(mut field)` rather than moving the field
  directly.
* **Compiler faults:** None encountered on v0.0.30 across the library, the 636-case
  conformance suite, `axi_toolkit.http`, or standalone native binary builds.

## Licence

MIT; see [`LICENSE`](LICENSE).
