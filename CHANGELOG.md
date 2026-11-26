# Changelog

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
