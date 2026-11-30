# Changelog

## [0.5.0](https://github.com/sean-reid/relay/compare/v0.4.0...v0.5.0) (2026-11-30)


### ⚠ BREAKING CHANGES

* check Lean proofs against a trusted export ([#79](https://github.com/sean-reid/relay/issues/79))

### Features

* answer questions from the dashboard ([#72](https://github.com/sean-reid/relay/issues/72)) ([dc8cc52](https://github.com/sean-reid/relay/commit/dc8cc52a41a8ef2abbed731bdabbc6d0cddc30fb))
* ask the owner a question and resume with the answer ([#67](https://github.com/sean-reid/relay/issues/67)) ([70312d1](https://github.com/sean-reid/relay/commit/70312d131d91fdbf1cb30a81f92521c12725ce2a))
* check Lean proofs against a trusted export ([#79](https://github.com/sean-reid/relay/issues/79)) ([21709c2](https://github.com/sean-reid/relay/commit/21709c261442571384bb950abcd1e2f71cc49d41))
* derive a run's deadline from its waits and add the on_request policy ([#69](https://github.com/sean-reid/relay/issues/69)) ([2d85e95](https://github.com/sean-reid/relay/commit/2d85e957ce0af23d29057fe2d82d3551fad3a7e2))
* group a handoff's tasks into milestones and store their records ([#74](https://github.com/sean-reid/relay/issues/74)) ([7d189ec](https://github.com/sean-reid/relay/commit/7d189ecde3d2d4459049fad3e9adf02faa0f957a))
* keep one GitHub session across publishes and honour rate limits ([#71](https://github.com/sean-reid/relay/issues/71)) ([79f5382](https://github.com/sean-reid/relay/commit/79f5382dbf2ad658dd440438413c118fc8d53282))
* retry infrastructure failures without end and stop runs past their deadline ([#73](https://github.com/sean-reid/relay/issues/73)) ([4115a90](https://github.com/sean-reid/relay/commit/4115a903ae840de51122d2b601fdc4ee1db45fb7))
* work every run from one controller process and publish the ones that pass ([#77](https://github.com/sean-reid/relay/issues/77)) ([ebbc5b5](https://github.com/sean-reid/relay/commit/ebbc5b589a26ee556c0590cd75a9c09556745c36))

## [0.4.0](https://github.com/sean-reid/relay/compare/v0.3.0...v0.4.0) (2026-11-28)


### ⚠ BREAKING CHANGES

* list each run with a stored summary of its tasks, spend, and blocker ([#62](https://github.com/sean-reid/relay/issues/62))

### Features

* add a script that publishes the built dashboard ([#61](https://github.com/sean-reid/relay/issues/61)) ([7a7423b](https://github.com/sean-reid/relay/commit/7a7423b7f9ae443d8e714b72a9f14a13f7ab2c0b))
* add Budget and Decisions to the API and dashboard ([#55](https://github.com/sean-reid/relay/issues/55)) ([a390d02](https://github.com/sean-reid/relay/commit/a390d02feb40ca8d1014faeb2dd33896402dcfe0))
* **infra:** set the API month limit from a variable ([#57](https://github.com/sean-reid/relay/issues/57)) ([4ea154c](https://github.com/sean-reid/relay/commit/4ea154c5caa20613f885fc07688501d7f0b7340a))
* list each run with a stored summary of its tasks, spend, and blocker ([#62](https://github.com/sean-reid/relay/issues/62)) ([df8ef4f](https://github.com/sean-reid/relay/commit/df8ef4f69151c08e12f670467c8efc64c313030b))
* publish a run from the dashboard ([#63](https://github.com/sean-reid/relay/issues/63)) ([eaef7dc](https://github.com/sean-reid/relay/commit/eaef7dcde9db584750024ce65e3a04c17b5f83b3))

## [0.3.0](https://github.com/sean-reid/relay/compare/v0.2.0...v0.3.0) (2026-11-27)


### Features

* **api:** control API with presigned uploads and a CLI client ([#51](https://github.com/sean-reid/relay/issues/51)) ([cc51fec](https://github.com/sean-reid/relay/commit/cc51fec5d9b807df6ce6cdb7fa9eaa32c804f18e))
* **dashboard:** installable dashboard shell with login, Runs, and Run detail ([#52](https://github.com/sean-reid/relay/issues/52)) ([b9355ee](https://github.com/sean-reid/relay/commit/b9355eee329d357b24bee54f736d25d1ab43ac1b))
* held-out checks the worker never sees ([#50](https://github.com/sean-reid/relay/issues/50)) ([934480f](https://github.com/sean-reid/relay/commit/934480fe8992c4d4946e84949472d420e5b02180))
* read CLI settings from ~/.relay/env and add a controller role ([#40](https://github.com/sean-reid/relay/issues/40)) ([af3dc0d](https://github.com/sean-reid/relay/commit/af3dc0daae51b87080db61aceeebe81afda971d8))
* **store:** keep attempt evidence in the store ([#47](https://github.com/sean-reid/relay/issues/47)) ([f9ccb34](https://github.com/sean-reid/relay/commit/f9ccb3478c2bea80a4a9de17a9c150a23e8a793c))
* **store:** one store seam for the file store and DynamoDB with S3 ([#45](https://github.com/sean-reid/relay/issues/45)) ([c68b75d](https://github.com/sean-reid/relay/commit/c68b75d99fdb1cf56320946b25078f3be4319aca))


### Bug Fixes

* **controller:** give Linux sandboxes no network and a unix socket to the gateway ([#48](https://github.com/sean-reid/relay/issues/48)) ([bb347ed](https://github.com/sean-reid/relay/commit/bb347ed14bc0eb6575c48c7a01dbbaad4b8fd8a1))
* **controller:** refuse a candidate that changes nothing ([#42](https://github.com/sean-reid/relay/issues/42)) ([a48a044](https://github.com/sean-reid/relay/commit/a48a044e7099e6c3345ec4eb0a48b2713209b911))
* **controller:** say when a check program is not on the controller's PATH ([#39](https://github.com/sean-reid/relay/issues/39)) ([5fcbc19](https://github.com/sean-reid/relay/commit/5fcbc195214e1a17411d4e4ca71f6ef9992d6c07))
* **gateway:** answer a request with no credential 401, not 500 ([#49](https://github.com/sean-reid/relay/issues/49)) ([46475d6](https://github.com/sean-reid/relay/commit/46475d6fa13049493be36011df5545486b8f2d3b))

## [0.2.0](https://github.com/sean-reid/relay/compare/v0.1.0...v0.2.0) (2026-11-26)


### Features

* **cli:** add owner login, logout, and whoami ([#37](https://github.com/sean-reid/relay/issues/37)) ([4ec038b](https://github.com/sean-reid/relay/commit/4ec038b1bab800b86dfbfbc0008fc00d0b88573f))
* **cli:** open pull requests with a conventional title and a readable body ([#30](https://github.com/sean-reid/relay/issues/30)) ([750a5ae](https://github.com/sean-reid/relay/commit/750a5ae20ad77cfcc1802f91b33e84870341cb42))
* **controller:** commit as a GitHub App bot ([#25](https://github.com/sean-reid/relay/issues/25)) ([1e576e1](https://github.com/sean-reid/relay/commit/1e576e154918a8c8a41465484d7dde2e97cfc4ba))
* refuse reserved paths, scan candidate additions, and vet checkpoint identity ([#34](https://github.com/sean-reid/relay/issues/34)) ([c6f1bdb](https://github.com/sean-reid/relay/commit/c6f1bdb45de782af0201be07056c8e74eca409ef))
* **store:** keep bundle inputs in S3 ([#35](https://github.com/sean-reid/relay/issues/35)) ([79988a2](https://github.com/sean-reid/relay/commit/79988a2a0a60abf7f578154ab34448ce2b91be26))
* **store:** keep run records and events in DynamoDB ([#36](https://github.com/sean-reid/relay/issues/36)) ([09970dd](https://github.com/sean-reid/relay/commit/09970dd4cb3d31d849d40e56b18bf729927ed684))


### Bug Fixes

* **cli:** publish a finished run without the GitHub App ([#26](https://github.com/sean-reid/relay/issues/26)) ([efd71e4](https://github.com/sean-reid/relay/commit/efd71e41ec4f56120293d2fd5157ca81886b29ba))
* **gateway:** silence the expected LiteLLM startup lines ([#29](https://github.com/sean-reid/relay/issues/29)) ([23b478f](https://github.com/sean-reid/relay/commit/23b478ff2d7524a8e69e92b0a12b11838058ec0f))
* let the lock re-resolve with a dynamic root version ([#31](https://github.com/sean-reid/relay/issues/31)) ([7f49a0b](https://github.com/sean-reid/relay/commit/7f49a0b65a214cbd355ac504b11f795aea6c9c19))
* read package versions from version.txt ([#28](https://github.com/sean-reid/relay/issues/28)) ([9cccaf6](https://github.com/sean-reid/relay/commit/9cccaf6b12574da03bc68c0477ad9865eff0eb6e))
* **report:** say when a run has integrated nothing ([#32](https://github.com/sean-reid/relay/issues/32)) ([83141a4](https://github.com/sean-reid/relay/commit/83141a488a3f009dc744c8cb25796cba1e74e4a4))

## 0.1.0 (2026-11-26)


### Features

* **cli:** add agentctl prepare with exact source capture ([#5](https://github.com/sean-reid/relay/issues/5)) ([33a42e9](https://github.com/sean-reid/relay/commit/33a42e93018ae03dd2264dc8cda6b447e8c9a6e7))
* **cli:** add agentctl submit, status, and report with a local run store ([#6](https://github.com/sean-reid/relay/issues/6)) ([ff33e90](https://github.com/sean-reid/relay/commit/ff33e9023a3329780247ed6fc2581ef807bb72fe))
* **cli:** publish a finished run as a pull request ([#14](https://github.com/sean-reid/relay/issues/14)) ([55dbdc8](https://github.com/sean-reid/relay/commit/55dbdc871e4400533af37aebc88415f2d6beb338))
* **cli:** publish as a GitHub App instead of the owner's SSH key ([#18](https://github.com/sean-reid/relay/issues/18)) ([4c16a9a](https://github.com/sean-reid/relay/commit/4c16a9add41f0c35aaf7acd190f61698b9d957cc))
* **controller:** carry a queued run through its tasks locally ([#11](https://github.com/sean-reid/relay/issues/11)) ([aca6610](https://github.com/sean-reid/relay/commit/aca6610571d3f673181d41204cb351099a1f677d))
* **controller:** run workers and checks in a locked-down container ([#13](https://github.com/sean-reid/relay/issues/13)) ([d78969b](https://github.com/sean-reid/relay/commit/d78969bdcceafa04d56fe50e7a8096dd5b6daead))
* **domain:** add handoff contracts, state machines, and published schemas ([#1](https://github.com/sean-reid/relay/issues/1)) ([6fc8330](https://github.com/sean-reid/relay/commit/6fc833066af10f823cab2f377b2a8181af4d6674))
* **gateway:** add reservation and settlement accounting ([#2](https://github.com/sean-reid/relay/issues/2)) ([f235237](https://github.com/sean-reid/relay/commit/f235237704e374aff989cb95de3f05493aca37c0))
* **gateway:** serve workers through a LiteLLM proxy with attempt credentials ([#3](https://github.com/sean-reid/relay/issues/3)) ([91ab3e5](https://github.com/sean-reid/relay/commit/91ab3e5355ad44bc5329f604efc0a52ff2cf7823))
* **infra:** declare the control plane in OpenTofu ([#9](https://github.com/sean-reid/relay/issues/9)) ([853b988](https://github.com/sean-reid/relay/commit/853b988be0c1f93b80cfb52482eafa233b77b57f))
* protect the files a command check runs ([#12](https://github.com/sean-reid/relay/issues/12)) ([0db5545](https://github.com/sean-reid/relay/commit/0db5545f6d5e61545a026d3f39a2a377ad02a74c))
* **routing:** add a typed client for the Jev classification model ([#10](https://github.com/sean-reid/relay/issues/10)) ([50407bd](https://github.com/sean-reid/relay/commit/50407bd17fcbea03ebca0b8fe2f07b854c1cc32d))
* **worker:** add relay-worker run to carry a run with agent sessions in containers ([#17](https://github.com/sean-reid/relay/issues/17)) ([668ee63](https://github.com/sean-reid/relay/commit/668ee6356081eb05834f31317f6a8b942290bd34))
* **worker:** run task attempts as agent sessions behind the metering gateway ([#15](https://github.com/sean-reid/relay/issues/15)) ([97f86ce](https://github.com/sean-reid/relay/commit/97f86ced32a71b5a049f03c68e9390efd7138bf8))
