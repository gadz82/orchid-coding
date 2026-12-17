# CHANGELOG

<!-- version list -->

## v1.3.0 (2026-12-17)

### Bug Fixes

- **api**: Harden cursor parsing, queued reads, source errors and bounded SSE pages
  ([`1503e95`](https://github.com/gadz82/orchid-coding/commit/1503e954782a4849b299fe3f7ced105abd0ee7e5))

- **api**: Preserve queued run_not_found and bound cursor range
  ([`1bcbb9f`](https://github.com/gadz82/orchid-coding/commit/1bcbb9fedee53326a364474ca9e2b3d60244847e))

- **cache**: Enforce repo-wide eviction across scopes and lighten cache bookkeeping
  ([`0f4499d`](https://github.com/gadz82/orchid-coding/commit/0f4499d718f7d29f2193b5ea29be2c9b1cb30154))

- **cache**: Preserve key redaction boundary, export cache type and make prune atomic
  ([`e66d916`](https://github.com/gadz82/orchid-coding/commit/e66d9160ed8cfbca6754acd02ec68bf2fb0ffbf9))

- **cache**: Verify repo bound on every put at cache ceiling
  ([`f062e88`](https://github.com/gadz82/orchid-coding/commit/f062e882fcf132e1698e80b047597e9163f66593))

- **calibration**: Tighten audit metrics, sweep calls, validation and evidence checks
  ([`575d512`](https://github.com/gadz82/orchid-coding/commit/575d5123be93fe2c7b5fa1c817da647f5413cb1a))

- **cli**: Flush REPL buffered progress and harden denylist, paths and history probes
  ([`4f0210b`](https://github.com/gadz82/orchid-coding/commit/4f0210b56bed37b67584df5f9eff61fa56c5b5d7))

- **cli**: Handle progress readiness, SIGINT, status retries and defensive rendering
  ([`15b5c8f`](https://github.com/gadz82/orchid-coding/commit/15b5c8fc13df9dfb9d528567d04d9e68c28599b1))

- **cli**: Pass full REPL line to readline completion and roll back all state
  ([`9f9fd2b`](https://github.com/gadz82/orchid-coding/commit/9f9fd2b020aa81e222c2e7a20f7d0c02b8443fec))

- **cli**: Propagate root colour option, validate empty values and tighten diff classification
  ([`7132b3e`](https://github.com/gadz82/orchid-coding/commit/7132b3ee2cf142bfd860eeb90bb7263bc682fda7))

- **cli**: Recompute REPL completer on each new Tab invocation
  ([`e36bee2`](https://github.com/gadz82/orchid-coding/commit/e36bee2748e4d26849847ba2bba140b0cee68733))

- **coding**: Harden preset model resolution and interactive config
  ([`663dbd9`](https://github.com/gadz82/orchid-coding/commit/663dbd9b1d37bceb0b7c61a7be328f43fb7d688d))

- **coding**: Inject resolved models across null overrides
  ([`406175e`](https://github.com/gadz82/orchid-coding/commit/406175ee815acd5b670e1853d294c65993241b65))

- **coding**: Preserve explicit agent llm blocks over defaults
  ([`270171f`](https://github.com/gadz82/orchid-coding/commit/270171f7fd47170b7d1c36b59f71c7de211c7c70))

- **council**: Account invocation decisions and reconcile fallback audit
  ([`95ccbb1`](https://github.com/gadz82/orchid-coding/commit/95ccbb1dbee524205c5f8d092abf7a4e20b15ea8))

- **council**: Map huge integer conversions to typed validation errors
  ([`990295a`](https://github.com/gadz82/orchid-coding/commit/990295a17a9351c6411dbfd08afbdd37521a3f3a))

- **council**: Normalize judge results, bound latencies/usage and harden step inputs
  ([`31a5aae`](https://github.com/gadz82/orchid-coding/commit/31a5aae314fc687e7afcee1095940a47df32b603))

- **decisions**: Bound audit JSON, validate counting inputs and decision_models config
  ([`c3c29e2`](https://github.com/gadz82/orchid-coding/commit/c3c29e2cfbc65cd0a0dc29c63e3f23034571bb62))

- **report**: Honor injected verifier/provider, structured UTF-8 errors and embedded signed summary
  verification
  ([`c62a732`](https://github.com/gadz82/orchid-coding/commit/c62a732f60ee7bc6432dce045a3918d9ab9cdfe0))

- **report**: Use UUIDv7 anchor for P-141 integrity docblock
  ([`c1b7ec3`](https://github.com/gadz82/orchid-coding/commit/c1b7ec3c9b2a62b9d8577c2527d64118510ccada))

- **review**: Gate diff-risk tokens, fallback on unavailable reviewer and quota routes
  ([`a06f68a`](https://github.com/gadz82/orchid-coding/commit/a06f68a4173d9511f9a9cd3b06c7f270677d8b45))

- **symbols**: Refresh warm cache stats, enforce hit-only eviction and consume git diagnostics
  ([`c1c6a6f`](https://github.com/gadz82/orchid-coding/commit/c1c6a6f6df48e835605649e83b5c87e14c66e5bb))

- **v2**: Close CR findings in boundary/contract tests and verification docs
  ([`d022611`](https://github.com/gadz82/orchid-coding/commit/d02261134ff44246e34934158ee5498c8afbb180))

### Documentation

- **context**: Record orchid-coding v2 iteration guidance
  ([`9afe53d`](https://github.com/gadz82/orchid-coding/commit/9afe53d1e6684d2b71da881c51ccfe9de17d903f))

- **v2**: Record final verification timings and boundary coverage
  ([`f4f1722`](https://github.com/gadz82/orchid-coding/commit/f4f17220bcdd2874d900613b5df177f6565e535b))

### Features

- **api**: Stream tenant-scoped run events over SSE with facade watch API
  ([`b8cb724`](https://github.com/gadz82/orchid-coding/commit/b8cb72476b4bc5de46344fcb30388c3181de93d3))

- **cache**: Versioned symbol cache metadata, migration v006 and bounded eviction
  ([`0bef555`](https://github.com/gadz82/orchid-coding/commit/0bef555b53e6a632417117d3b5854b7dae00dbf5))

- **calibration**: Add promotion rubric dataset v2 and threshold sweep
  ([`223b2d3`](https://github.com/gadz82/orchid-coding/commit/223b2d3cf8f4d2c95e0eadd02a68b016974dc350))

- **cli**: Add live progress rendering and watch attach/reconnect command
  ([`3d52cb6`](https://github.com/gadz82/orchid-coding/commit/3d52cb6e0c4dafaa131e1594fd11388362994db1))

- **cli**: Add REPL slash help, validation suggestions and completion
  ([`dbda2c3`](https://github.com/gadz82/orchid-coding/commit/dbda2c30f920ab86bc5c31bedf2507433f244fa2))

- **cli**: Add semantic theme, colour controls and accessible approval rendering
  ([`2cc5e70`](https://github.com/gadz82/orchid-coding/commit/2cc5e70ed18372be525c8702ec676241844063d8))

- **coding**: Built-in agent preset and fail-closed model resolution
  ([`13e19e6`](https://github.com/gadz82/orchid-coding/commit/13e19e6cf7fa27a39a67d174bb1801ab08af1f56))

- **council**: Add council config, agent policy, pipeline contract and adapters
  ([`d32cc0e`](https://github.com/gadz82/orchid-coding/commit/d32cc0e4d08eea3bf5b3c1313210590423b4ae4f))

- **council**: Execute council pipeline with selected edits and safe fallbacks
  ([`fda234c`](https://github.com/gadz82/orchid-coding/commit/fda234c6071c0f007b69d17204797c0df5b7afa7))

- **decisions**: Register coding decision points and add deterministic runner
  ([`b6b4607`](https://github.com/gadz82/orchid-coding/commit/b6b46072de60405bb622ee2606b74464c724d4d1))

- **events**: Add durable redacted run event store and recording
  ([`d3c69ee`](https://github.com/gadz82/orchid-coding/commit/d3c69eecdc4019fe65c3f28f32892f66e6996e8e))

- **report**: Canonical report integrity digest, HMAC signing, verify CLI/API
  ([`c8f0d16`](https://github.com/gadz82/orchid-coding/commit/c8f0d165c9506c8b9d79a403546a3a099b179f6b))

- **review**: Risk-tiered reviewer pool with diff_risk routing
  ([`c1509c8`](https://github.com/gadz82/orchid-coding/commit/c1509c84636049223aac3c89fe44ef746f402a54))

- **symbols**: Incremental repo-map refresh, stats CLI and performance evidence
  ([`eae1027`](https://github.com/gadz82/orchid-coding/commit/eae102732c9eec1f6ea3f66dd4a0d8373e54c960))

### Testing

- **cli**: Strip ANSI from help output before assertions
  ([`fbe6470`](https://github.com/gadz82/orchid-coding/commit/fbe6470a8bcd535d05a4b0785f2a3b4e510328d2))

- **v2**: Add boundary and compatibility contracts, align docs and verification record
  ([`23c194e`](https://github.com/gadz82/orchid-coding/commit/23c194e9c92005a9903ff05e7c0d6efd5fddc3ca))

- **v2**: Guard absolute alias and dynamic imports in boundary checks
  ([`38fdf92`](https://github.com/gadz82/orchid-coding/commit/38fdf920c4dcb67aae68b04baba657a4b0368869))


## v1.2.0 (2026-12-16)

### Bug Fixes

- **calibration**: Correct measured prose and harden evidence validation
  ([`3cbb69c`](https://github.com/gadz82/orchid-coding/commit/3cbb69cc8c6e71d0136ace18548060645a290978))

### Documentation

- **context**: Record P-127 live benchmark and rubric guidance
  ([`a07bb7d`](https://github.com/gadz82/orchid-coding/commit/a07bb7d44e72394dd57fbdc69c24378ad37ac15d))

### Features

- **benchmark**: Publish live model evidence and promotion rubric calibration
  ([`316ab8f`](https://github.com/gadz82/orchid-coding/commit/316ab8fd35e7317b4af075110d3b1a250f3fa7b4))


## v1.1.0 (2026-12-16)

### Bug Fixes

- **benchmark**: Enforce check modes and exercise the model publication path
  ([`d353036`](https://github.com/gadz82/orchid-coding/commit/d3530366f9c68a40fd8052d417e289ea10906e33))

### Documentation

- **context**: Record P-126 benchmark guidance
  ([`f659bf3`](https://github.com/gadz82/orchid-coding/commit/f659bf3630c8ace5f7423afeb764180a6f0162a7))

### Features

- **benchmark**: Complete the v1 twenty-task suite and calibrate gates
  ([`c2756dc`](https://github.com/gadz82/orchid-coding/commit/c2756dc49b97bbc37ab0db5150ae662bd6b6653b))


## v1.0.1 (2026-12-15)

### Bug Fixes

- **hardening**: Close v1 residual edges R-16..R-20
  ([`fa27486`](https://github.com/gadz82/orchid-coding/commit/fa274862a484ec3260771b16c17799f222f70ca2))

- **hardening**: Correct post-evaluation dedupe audit and docs binding wording
  ([`7a6b25f`](https://github.com/gadz82/orchid-coding/commit/7a6b25fdd9f16add6f717171a6919d9c33c848d4))

### Documentation

- **context**: Record P-125 hardening guidance
  ([`beeae77`](https://github.com/gadz82/orchid-coding/commit/beeae778fa5a45c155d1b958de320291f361aa55))

- **hardening**: Align proposed supersede wording
  ([`e637101`](https://github.com/gadz82/orchid-coding/commit/e637101f33ba2af776048f09893b11d997dfc4d1))

- **hardening**: Align remaining supersede wording
  ([`17fae4a`](https://github.com/gadz82/orchid-coding/commit/17fae4ad168df4b5d92f343c56d85662b9491dce))

- **hardening**: Finish binding and clip notice alignment
  ([`3380063`](https://github.com/gadz82/orchid-coding/commit/338006354e20be5d38f2fee04eb8870a633938f5))


## v1.0.0 (2026-12-15)

- Initial Release
