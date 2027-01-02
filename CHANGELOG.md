# Changelog

## [0.17.1](https://github.com/sean-reid/relay/compare/v0.17.0...v0.17.1) (2027-01-02)


### Bug Fixes

* say at submit when relay can't publish to a repository ([#670](https://github.com/sean-reid/relay/issues/670)) ([bd8c927](https://github.com/sean-reid/relay/commit/bd8c927af3a16c153e520aa4db74d4f6dc0d68c2))

## [0.17.0](https://github.com/sean-reid/relay/compare/v0.16.2...v0.17.0) (2027-01-01)


### Features

* run relay cloud from an installed wheel ([#667](https://github.com/sean-reid/relay/issues/667)) ([eb82d7d](https://github.com/sean-reid/relay/commit/eb82d7da42120a57e4f9af98a73eb56afc0749fb))

## [0.16.2](https://github.com/sean-reid/relay/compare/v0.16.1...v0.16.2) (2027-01-01)


### Bug Fixes

* count every kind of short-disk hold and ask after repeats ([#664](https://github.com/sean-reid/relay/issues/664)) ([81f4275](https://github.com/sean-reid/relay/commit/81f4275f9e96c092324279d3a2c3b2ba0e468c34))
* join the relay server thread before the worker exits ([#660](https://github.com/sean-reid/relay/issues/660)) ([ffa9da7](https://github.com/sean-reid/relay/commit/ffa9da72350cb469c107ae95ebecf65a12fcc75d))
* show live spend on the runs list ([#661](https://github.com/sean-reid/relay/issues/661)) ([95318ae](https://github.com/sean-reid/relay/commit/95318ae33170a796d1fe20e8267b351a2a72dca9))

## [0.16.1](https://github.com/sean-reid/relay/compare/v0.16.0...v0.16.1) (2026-12-31)


### Bug Fixes

* write the controller's messages in the run page's plain words ([#656](https://github.com/sean-reid/relay/issues/656)) ([86fad5c](https://github.com/sean-reid/relay/commit/86fad5cf56e4e44f61f3cabed896e15c85e86ff2))

## [0.16.0](https://github.com/sean-reid/relay/compare/v0.15.0...v0.16.0) (2026-12-31)


### Features

* record routing advice for every repository, with an opt-out and a daily cap ([#644](https://github.com/sean-reid/relay/issues/644)) ([b098d8e](https://github.com/sean-reid/relay/commit/b098d8e2073b79ad525eec5365fa9b0694da0d1b))
* show what a running task is doing on the run page ([#641](https://github.com/sean-reid/relay/issues/641)) ([6819e66](https://github.com/sean-reid/relay/commit/6819e66492844c2f962007ddbebd757af8e3447a))


### Bug Fixes

* **cloud:** check the API function is readable before changing any limit ([#643](https://github.com/sean-reid/relay/issues/643)) ([493df25](https://github.com/sean-reid/relay/commit/493df25716ddb0100f96092747924635b212e226)), refs [#629](https://github.com/sean-reid/relay/issues/629)
* **cloud:** refuse a month limit the worker can't start with ([#642](https://github.com/sean-reid/relay/issues/642)) ([82ef6e0](https://github.com/sean-reid/relay/commit/82ef6e0792dc69557bf3aec89d1d7b03c327a42d)), refs [#627](https://github.com/sean-reid/relay/issues/627)
* send the short-disk hold notice to the phone ([#653](https://github.com/sean-reid/relay/issues/653)) ([c4f5617](https://github.com/sean-reid/relay/commit/c4f5617765848b7cc5de96003ae4041d2aaef720))
* stop a container that fills its scratch space and fail its task ([#637](https://github.com/sean-reid/relay/issues/637)) ([0a41549](https://github.com/sean-reid/relay/commit/0a4154988aae3d2f8748d86f47eaebb5169091bc)), refs [#584](https://github.com/sean-reid/relay/issues/584)
* **test:** let the cloud stand-in server pick its own port ([#652](https://github.com/sean-reid/relay/issues/652)) ([9c0bc03](https://github.com/sean-reid/relay/commit/9c0bc030f3798e9ef3c71de8a692db75ccf9a36a))

## [0.15.0](https://github.com/sean-reid/relay/compare/v0.14.0...v0.15.0) (2026-12-31)


### Features

* add a snapshot check that holds a command's output to an expected diff ([#560](https://github.com/sean-reid/relay/issues/560)) ([196296b](https://github.com/sean-reid/relay/commit/196296b4bf55fb0816b1214751fe9a61743f5d69))
* add one relay command in front of the four CLIs ([#612](https://github.com/sean-reid/relay/issues/612)) ([05a1918](https://github.com/sean-reid/relay/commit/05a19185faf2dde748427e2b6b8c687dd754abcf))
* add the change acceptance level with a blocking diff review ([#564](https://github.com/sean-reid/relay/issues/564)) ([6762147](https://github.com/sean-reid/relay/commit/6762147ce79e1f43ccb44883d5d1dbb124df39de))
* answer a question from one link per option ([#588](https://github.com/sean-reid/relay/issues/588)) ([886d48f](https://github.com/sean-reid/relay/commit/886d48fcee88f1fc761c80255026773f19303641))
* **cloud:** raise the worker's month limit with one command ([#624](https://github.com/sean-reid/relay/issues/624)) ([80439ec](https://github.com/sean-reid/relay/commit/80439ec69597fa014dc50d9e869fde42182e857f))
* **cloud:** send notices through ntfy from a cloud install ([#621](https://github.com/sean-reid/relay/issues/621)) ([77f0ee3](https://github.com/sean-reid/relay/commit/77f0ee30877cf9a3028eb4476e4480a831d432e3))
* **controller:** run Playwright checks in a Chromium sandbox ([#559](https://github.com/sean-reid/relay/issues/559)) ([9bc4e3a](https://github.com/sean-reid/relay/commit/9bc4e3a64c931bd802df1cdc69437ae00545c53f))
* **dashboard:** put failed runs and open questions where I look first ([#591](https://github.com/sean-reid/relay/issues/591)) ([543e53e](https://github.com/sean-reid/relay/commit/543e53e29fb11b1e97039b94e006cb3f435f32d6))
* **dashboard:** say what a run cost and where it stands in plain words ([#636](https://github.com/sean-reid/relay/issues/636)) ([d0c604f](https://github.com/sean-reid/relay/commit/d0c604fe615a03735cfcaebd0d98c8fbd6622c3f))
* **dashboard:** show a failed check's output on the run page ([#609](https://github.com/sean-reid/relay/issues/609)) ([10985fc](https://github.com/sean-reid/relay/commit/10985fcddb3e56503464aad85f266e9917ba1049))
* install relay from a release wheel without cloning ([#640](https://github.com/sean-reid/relay/issues/640)) ([7740a32](https://github.com/sean-reid/relay/commit/7740a32fa026bb3cdc65b5f853a63cf009e170ce))
* let handoffs move a failing task to a stronger model by default ([#634](https://github.com/sean-reid/relay/issues/634)) ([4a89236](https://github.com/sean-reid/relay/commit/4a89236ff062524e191f68edac82aba32cdb6b32))
* let readers carry several running steps of one run ([#587](https://github.com/sean-reid/relay/issues/587)) ([b204c4e](https://github.com/sean-reid/relay/commit/b204c4ee8019f315f0b9ea6cbd93c5ba386c4ee3))
* move the standard and top tiers to the newest model versions ([#639](https://github.com/sean-reid/relay/issues/639)) ([4d2f18e](https://github.com/sean-reid/relay/commit/4d2f18e01699230599b68c2d67ed21d9f6d6482a))
* name the project and the next step in every notice ([#590](https://github.com/sean-reid/relay/issues/590)) ([e58a2e5](https://github.com/sean-reid/relay/commit/e58a2e555e466662f8bd9048ef58210c93105a15))
* name the relay command in every hint and help line ([#632](https://github.com/sean-reid/relay/issues/632)) ([98f20c1](https://github.com/sean-reid/relay/commit/98f20c137da4ad79068ae1fa5b2353eaf2ee117d))
* record what a handoff's checks cost to write ([#581](https://github.com/sean-reid/relay/issues/581)) ([0af5ef7](https://github.com/sean-reid/relay/commit/0af5ef75701049696f5b0fba8c6271233b8796a8))
* run Lean checks in prove when the image is there ([#580](https://github.com/sean-reid/relay/issues/580)) ([4521302](https://github.com/sean-reid/relay/commit/4521302bbb109f80e18ea344400008568649a8fd))
* send notices through ntfy ([#613](https://github.com/sean-reid/relay/issues/613)) ([9bee129](https://github.com/sean-reid/relay/commit/9bee129dc58744d03d7fe40c5d6cd430acb8cbc7))
* smooth the first local run ([#592](https://github.com/sean-reid/relay/issues/592)) ([497ac2c](https://github.com/sean-reid/relay/commit/497ac2cbdfc82a609211037e305d95db1c30d88c))
* **worker:** record a sandbox's anonymous and file memory beside its peak ([#569](https://github.com/sean-reid/relay/issues/569)) ([3d81d7f](https://github.com/sean-reid/relay/commit/3d81d7f77a5dd2b52e5698ec8e28bdc9eee54816))


### Bug Fixes

* ask the owner when a combined check's base run keeps being cut ([#635](https://github.com/sean-reid/relay/issues/635)) ([a665aae](https://github.com/sean-reid/relay/commit/a665aae059b94eb9701daf42c8a00748d217774e))
* blame a snapshot check's base-run fault on the handoff ([#577](https://github.com/sean-reid/relay/issues/577)) ([d142cc4](https://github.com/sean-reid/relay/commit/d142cc4664c0a4af50fe73384dc949d7815dd597))
* **controller:** break a tie between review answers by when the question was asked ([#570](https://github.com/sean-reid/relay/issues/570)) ([549fb83](https://github.com/sean-reid/relay/commit/549fb83e4277e50cf9dc26145495a26e5a9fe1dc))
* **controller:** clear a change task's disk holds when its merge conflicts ([#571](https://github.com/sean-reid/relay/issues/571)) ([116b0d7](https://github.com/sean-reid/relay/commit/116b0d7687fc681803829e965d94c8904055b05e))
* **controller:** find sandbox cgroups inside nested systemd slices ([#567](https://github.com/sean-reid/relay/issues/567)) ([bec25fe](https://github.com/sean-reid/relay/commit/bec25fe800240b569d283ba2294e375c0b23539e))
* **controller:** use a cgroup parent with a slash as written ([#572](https://github.com/sean-reid/relay/issues/572)) ([a7272f4](https://github.com/sean-reid/relay/commit/a7272f4de64fcb4e12e6149beb178fd3db533591))
* hide held-out check fields in run detail and the report ([#620](https://github.com/sean-reid/relay/issues/620)) ([443ffd3](https://github.com/sean-reid/relay/commit/443ffd3d1edf896ca987a973d4697ffb349b1c4d))
* hold a task refused funds that other attempts hold ([#589](https://github.com/sean-reid/relay/issues/589)) ([21b1d13](https://github.com/sean-reid/relay/commit/21b1d13e81ec189bdeb8eb39176678ddcb1157c4))
* keep the stuck-run notice's last sentence when many slots hang ([#617](https://github.com/sean-reid/relay/issues/617)) ([5597eb1](https://github.com/sean-reid/relay/commit/5597eb15b7e599e1384af12d52c5b1e74217691c))
* **lean:** count a refused tree in verify against the candidate ([#616](https://github.com/sean-reid/relay/issues/616)) ([fef9fd5](https://github.com/sean-reid/relay/commit/fef9fd5287cffe5b877be73d2e3dcc8cf4b0d38a))
* **lean:** fail a test file whose code forges a pass ([#558](https://github.com/sean-reid/relay/issues/558)) ([d9b3e41](https://github.com/sean-reid/relay/commit/d9b3e41b1391ed920039ff7e1c379328db286c46))
* say when a check's lines couldn't be counted ([#615](https://github.com/sean-reid/relay/issues/615)) ([2c33e10](https://github.com/sean-reid/relay/commit/2c33e10503b312f2cbf63c5532d38c2c724af9ae))
* show a damaged run instead of an error page ([#625](https://github.com/sean-reid/relay/issues/625)) ([7cfecfe](https://github.com/sean-reid/relay/commit/7cfecfe77d3dfb451a0252971faf11f8df538c39))
* type the nine files the next mypy rejects ([#608](https://github.com/sean-reid/relay/issues/608)) ([56b2d7c](https://github.com/sean-reid/relay/commit/56b2d7c19bf40428c458eff20415a48ee1aba780))
* type three places the next mypy rejects ([#631](https://github.com/sean-reid/relay/issues/631)) ([72df41e](https://github.com/sean-reid/relay/commit/72df41e20bf7ca6dedd6f448d99cbc6d91929f26))


### Performance

* reuse compiled upstream Lean modules across tasks ([#583](https://github.com/sean-reid/relay/issues/583)) ([f44dd7a](https://github.com/sean-reid/relay/commit/f44dd7ae64f56ea9052cf122b416e444aa3d305c))
* weigh a Lean step at 5g and one CPU so two can run at once ([#578](https://github.com/sean-reid/relay/issues/578)) ([fddc83c](https://github.com/sean-reid/relay/commit/fddc83c4548260b52fec8d9985827e2c2f2eed13))


### Dependencies

* **dashboard:** raise minimatch to 11.0.31 ([#618](https://github.com/sean-reid/relay/issues/618)) ([9a3fdc6](https://github.com/sean-reid/relay/commit/9a3fdc6fa3ec4eab638f7cbe6a7c241fc7bd01b2))

## [0.14.0](https://github.com/sean-reid/relay/compare/v0.13.0...v0.14.0) (2026-12-19)


### Features

* let the owner set the token function's hourly limit ([#552](https://github.com/sean-reid/relay/issues/552)) ([40d5791](https://github.com/sean-reid/relay/commit/40d57910ea952f93ddfa4e5737ef2968cd59bfaa))


### Bug Fixes

* **cloud:** show what is deployed as the from figure of the limit and advice ([#557](https://github.com/sean-reid/relay/issues/557)) ([b009675](https://github.com/sean-reid/relay/commit/b0096751f5301327796b201d7c2beaca66fb024b))
* keep admission waits across a worker restart ([#553](https://github.com/sean-reid/relay/issues/553)) ([ade204c](https://github.com/sean-reid/relay/commit/ade204c470c780d908a1eb4af03d0505a958ddb1))
* **worker:** keep the error when a host stop cuts an attempt ([#551](https://github.com/sean-reid/relay/issues/551)) ([39f2e0b](https://github.com/sean-reid/relay/commit/39f2e0bedb1152cec1cf81a98f3aac391340d3ce))

## [0.13.0](https://github.com/sean-reid/relay/compare/v0.12.0...v0.13.0) (2026-12-18)


### Features

* carry the finished sub-tasks of a split task into a new run ([#474](https://github.com/sean-reid/relay/issues/474)) ([3acc2ef](https://github.com/sean-reid/relay/commit/3acc2ef43498dab8b1aad4ce71a5be671a1b6778))
* **cloud:** update a running worker by draining it to the new release ([#532](https://github.com/sean-reid/relay/issues/532)) ([60ba692](https://github.com/sean-reid/relay/commit/60ba692802e23fd6c7f7e6e8832ad910e0897ae0))
* **controller:** grade the tests a change adds against the base code ([#473](https://github.com/sean-reid/relay/issues/473)) ([b693d69](https://github.com/sean-reid/relay/commit/b693d696a47ce900ba27d59008a7a8a5b07aa80a))
* **controller:** label each attempt's containers so cancel and the sweep can tell attempts apart ([#529](https://github.com/sean-reid/relay/issues/529)) ([e0011d1](https://github.com/sean-reid/relay/commit/e0011d1437bcc33cc0a1153df6040c79833cf627))
* **controller:** name the failing test in Lean held-out feedback ([#539](https://github.com/sean-reid/relay/issues/539)) ([f90ac22](https://github.com/sean-reid/relay/commit/f90ac22495ebe5620258a981bb63fa7bab4f1a51))
* **dashboard:** show what the breaker found on the run page ([#475](https://github.com/sean-reid/relay/issues/475)) ([dd37802](https://github.com/sean-reid/relay/commit/dd378027d544d18e695297a2f4716fa4e5191bf5))
* **infra:** build sandbox images once in CodeBuild and pull them from ECR ([#470](https://github.com/sean-reid/relay/issues/470)) ([aa261b0](https://github.com/sean-reid/relay/commit/aa261b02e47c99650531a0148c49397d3473a99a))
* lower the slot ceiling after a rate limit ([#548](https://github.com/sean-reid/relay/issues/548)) ([133b408](https://github.com/sean-reid/relay/commit/133b40836099dc76776cfb019a0fcdc28fe766ae))
* **prove:** run every check on a reference solution with --reference ([#541](https://github.com/sean-reid/relay/issues/541)) ([bb21bfe](https://github.com/sean-reid/relay/commit/bb21bfee8139f7146edb09b16bcfd87c013f3753))
* run Lean 4.37.0 code tasks in an environment without Mathlib ([#492](https://github.com/sean-reid/relay/issues/492)) ([eec1fc6](https://github.com/sean-reid/relay/commit/eec1fc6e5570207fa214462be58091771f5833ca))
* run up to two attempts at once under an admission budget ([#546](https://github.com/sean-reid/relay/issues/546)) ([b61388d](https://github.com/sean-reid/relay/commit/b61388d785ce048f26af99f36d447ffa6e4a25e2))
* show each slot and capacity waits on the dashboard ([#550](https://github.com/sean-reid/relay/issues/550)) ([3a65708](https://github.com/sean-reid/relay/commit/3a65708ed1de4a124332bb5c82fbd6b71bc61219))
* show the owner which held-out tests a stuck task fails ([#540](https://github.com/sean-reid/relay/issues/540)) ([7804de0](https://github.com/sean-reid/relay/commit/7804de0978878eb80f751bbe4e58aa602efa78cf))
* warn when feedback can name no test, and when feedback_shows_output is set ([#538](https://github.com/sean-reid/relay/issues/538)) ([2c43856](https://github.com/sean-reid/relay/commit/2c4385684614f34481681af0e5c0f381b9ffa8b9))
* **worker:** publish host memory and disk metrics and alarm on them ([#525](https://github.com/sean-reid/relay/issues/525)) ([b9d7b6e](https://github.com/sean-reid/relay/commit/b9d7b6ef82b424b93a3aa49c01c235bd85742ff9))
* **worker:** record each attempt's peak memory, CPU, tokens per minute and rate limits ([#526](https://github.com/sean-reid/relay/issues/526)) ([f3a35ed](https://github.com/sean-reid/relay/commit/f3a35ed834292db99dc0f99c50f04cffe6aef45c))


### Bug Fixes

* **controller:** cap sandbox CPUs and put every sandbox under one memory ceiling ([#523](https://github.com/sean-reid/relay/issues/523)) ([fe62542](https://github.com/sean-reid/relay/commit/fe62542ae13365398593e6e7b710b5fc624ec652))
* **controller:** delete a run's workspace once the run is over ([#524](https://github.com/sean-reid/relay/issues/524)) ([e3712bd](https://github.com/sean-reid/relay/commit/e3712bd14e883d8e3a52cd0124879d9902206c3a))
* **controller:** hold the store while the worker's disk is full instead of failing runs ([#527](https://github.com/sean-reid/relay/issues/527)) ([100e62e](https://github.com/sean-reid/relay/commit/100e62e247c00a3fc78dac9c93b1d15679184999))
* **controller:** keep a candidate whose checks a kill interrupted, and skip backoff after a host stop ([#530](https://github.com/sean-reid/relay/issues/530)) ([e19da1d](https://github.com/sean-reid/relay/commit/e19da1db8f87cf91d41347fa458fd8b0baa84fbf))
* **controller:** read mocha, jest and pytest failures correctly in prove ([#476](https://github.com/sean-reid/relay/issues/476)) ([f199431](https://github.com/sean-reid/relay/commit/f1994317d64af5ef873b0ff742265c390a88abb5))
* count a slot past its step limit as hung ([#549](https://github.com/sean-reid/relay/issues/549)) ([86eb5af](https://github.com/sean-reid/relay/commit/86eb5afebdaa6b96345dfa9cde25234a383be004))
* **doc:** count prose words and one claim per source sentence ([#471](https://github.com/sean-reid/relay/issues/471)) ([f884f50](https://github.com/sean-reid/relay/commit/f884f50d65d38d4b9cbec3afea8f6e8558d2d1f8))
* **gateway:** wait out a provider rate limit inside the request instead of holding every run ([#531](https://github.com/sean-reid/relay/issues/531)) ([cf9044a](https://github.com/sean-reid/relay/commit/cf9044a87f3f77017577818039f6a3e55cc5f1b5))
* **images:** take the base image from Docker Hub in CI and from ECR Public elsewhere ([#500](https://github.com/sean-reid/relay/issues/500)) ([40c53d6](https://github.com/sean-reid/relay/commit/40c53d6b71c684ee694c9e18e201b9be0cac527a))
* **infra:** install uv outside pyenv in the image build ([#478](https://github.com/sean-reid/relay/issues/478)) ([bea7b40](https://github.com/sean-reid/relay/commit/bea7b404e5519f9722eee9b090114fe73064f486))
* **infra:** pull the base image from Amazon's public registry ([#491](https://github.com/sean-reid/relay/issues/491)) ([819aee9](https://github.com/sean-reid/relay/commit/819aee9f424da37b348a98e34bed8c9f7e4bea64))
* **infra:** stop the worker's wait when the image build fails, and say so in status ([#499](https://github.com/sean-reid/relay/issues/499)) ([318f803](https://github.com/sean-reid/relay/commit/318f803d0fcc8977ceecf6fc827758dad58f9531))
* **worker:** drain a stop for four minutes, then hold the attempt instead of crashing it ([#522](https://github.com/sean-reid/relay/issues/522)) ([66adbbd](https://github.com/sean-reid/relay/commit/66adbbdb9c5016cb507b522a408efd80c7847425))
* **worker:** keep the loop's temp files on the data volume instead of tmpfs ([#520](https://github.com/sean-reid/relay/issues/520)) ([a017cc5](https://github.com/sean-reid/relay/commit/a017cc555425952552eff5320caf34f2cf6695a9))
* **worker:** report a bad build-args line instead of crashing the image pull ([#497](https://github.com/sean-reid/relay/issues/497)) ([da57cc8](https://github.com/sean-reid/relay/commit/da57cc8bbf0bc2215c0d21b8267af8ee051e2995))

## [0.12.0](https://github.com/sean-reid/relay/compare/v0.11.0...v0.12.0) (2026-12-16)


### Features

* **cli:** take a version in language and refuse a repo pin the sandbox does not run ([#462](https://github.com/sean-reid/relay/issues/462)) ([ec48c52](https://github.com/sean-reid/relay/commit/ec48c52e535b98aa0479843291ffc6a8b56d3f4a))
* **controller:** accept a task an earlier task already did ([#457](https://github.com/sean-reid/relay/issues/457)) ([bf90597](https://github.com/sean-reid/relay/commit/bf90597b9f2d72024019dada0d0e4b3109bc7c1f))
* **controller:** mutate a reference solution in vet to find checks that miss ([#456](https://github.com/sean-reid/relay/issues/456)) ([499d142](https://github.com/sean-reid/relay/commit/499d142b404baaed01e40c09c995cc0a5860a357))
* hand off Lean code with tests through language: lean ([#445](https://github.com/sean-reid/relay/issues/445)) ([86242e4](https://github.com/sean-reid/relay/commit/86242e426e22786500ec10b45deea32552ee022f))
* **publish:** show what each requirement's checks prove in the pull request ([#467](https://github.com/sean-reid/relay/issues/467)) ([53e8bd2](https://github.com/sean-reid/relay/commit/53e8bd2b3e4064fddc269acae6174dcf0605d89f))
* try model-written wrong implementations against each check in vet ([#433](https://github.com/sean-reid/relay/issues/433)) ([217e8dc](https://github.com/sean-reid/relay/commit/217e8dc0c38d1b742819b79e604d7adf65af0eae))
* try to break a run's result after its checks pass ([#436](https://github.com/sean-reid/relay/issues/436)) ([2f3eafc](https://github.com/sean-reid/relay/commit/2f3eafc0e5c3f154b76250fe5bfd5981ec8461e7))


### Bug Fixes

* **cli:** protect the pytest config and test files a check reads ([#454](https://github.com/sean-reid/relay/issues/454)) ([cab7cc5](https://github.com/sean-reid/relay/commit/cab7cc55c336d9b6c54efde840b382914c2c82a1))
* **controller:** fail a Go package with a writable TestMain and test that held-out output stays hidden ([#468](https://github.com/sean-reid/relay/issues/468)) ([db9c6db](https://github.com/sean-reid/relay/commit/db9c6db23450879fd02baabed2ca639bee33c274))
* **controller:** match mutation quotes and keep survivor diffs in the vetting record ([#469](https://github.com/sean-reid/relay/issues/469)) ([f00e857](https://github.com/sean-reid/relay/commit/f00e85783061771f8daccdc676f4f5ff5cbfa8b1))
* count a breaker attempt's spend once and confirm a break by its expected line ([#443](https://github.com/sean-reid/relay/issues/443)) ([7906017](https://github.com/sean-reid/relay/commit/7906017465f20c8638eba09aa42ce6023b427a1c))
* **lean:** audit compiled modules for sorry and axioms in files the attempt changed ([#466](https://github.com/sean-reid/relay/issues/466)) ([a34579a](https://github.com/sean-reid/relay/commit/a34579ab3debbcf6edec39a70886c3a26959ff34))
* protect a nested conftest.py and keep held-out text out of feedback ([#434](https://github.com/sean-reid/relay/issues/434)) ([ecc7d41](https://github.com/sean-reid/relay/commit/ecc7d4172afee02a066eded67e62c28013a690a3))
* recover a breaker marker and count damaged breaker evidence in the summary ([#451](https://github.com/sean-reid/relay/issues/451)) ([5abbdf9](https://github.com/sean-reid/relay/commit/5abbdf96d9bb2a2d578d686631ae6e343185c2f3))
* show why a carried task reopened at run start ([#435](https://github.com/sean-reid/relay/issues/435)) ([05d2452](https://github.com/sean-reid/relay/commit/05d24528c629b4579e09faa8cf8e07fb792f8fcb))

## [0.11.0](https://github.com/sean-reid/relay/compare/v0.10.0...v0.11.0) (2026-12-14)


### Features

* answer a question with its default when the owner hasn't replied ([#428](https://github.com/sean-reid/relay/issues/428)) ([4334cdf](https://github.com/sean-reid/relay/commit/4334cdfce64e8a8660125031a39bb85dfd15d63f))
* answer a worker's question from the notification ([#422](https://github.com/sean-reid/relay/issues/422)) ([6bba13c](https://github.com/sean-reid/relay/commit/6bba13c5abf8ea6410f6966de0d7a2b142e3f311))
* carry a handoff's source and the issues it closes into its pull request ([#420](https://github.com/sean-reid/relay/issues/420)) ([d9ac030](https://github.com/sean-reid/relay/commit/d9ac03046dea54f49852a091ec09d7e84416d1e0))
* carry from a run kept in the cloud ([#410](https://github.com/sean-reid/relay/issues/410)) ([845a83a](https://github.com/sean-reid/relay/commit/845a83a764268ac175eaaa95a65037999877109c))
* carry passing tasks from an earlier run into a new one ([#403](https://github.com/sean-reid/relay/issues/403)) ([3942e4f](https://github.com/sean-reid/relay/commit/3942e4f7092cf417ee9d045c04e234d6c7e388a1))
* **cli:** open a failed attempt locally and rerun its check ([#419](https://github.com/sean-reid/relay/issues/419)) ([81848b6](https://github.com/sean-reid/relay/commit/81848b6cfdec377611cc442f57e2bf1c07053bcf))
* **cli:** protect lock files by default and warn about what won't install ([#413](https://github.com/sean-reid/relay/issues/413)) ([28550de](https://github.com/sean-reid/relay/commit/28550de372798c816e63eb2efcf67eace2801225))
* **cli:** show what a run carries in review, and map renamed tasks ([#407](https://github.com/sean-reid/relay/issues/407)) ([5580b7c](https://github.com/sean-reid/relay/commit/5580b7cecd35bb5c43767f48583142b771d16f78))
* **dashboard:** show carried, reopened and split tasks on the run page ([#423](https://github.com/sean-reid/relay/issues/423)) ([b5d4a63](https://github.com/sean-reid/relay/commit/b5d4a635493cc7dc78d801ef0967e1fdf275b5a7))
* evaluate a Lean statement on instances before submit ([#414](https://github.com/sean-reid/relay/issues/414)) ([a4d0280](https://github.com/sean-reid/relay/commit/a4d0280e0d9f6ea1bc2431fd1a0e6db44a31e35b))
* give a running task a hint from the CLI, the API or the dashboard ([#431](https://github.com/sean-reid/relay/issues/431)) ([7c7e17d](https://github.com/sean-reid/relay/commit/7c7e17d471cd5b711c05f0ea4be81a43a7d830f8))
* hand off a refactor with its current behavior as the bar ([#402](https://github.com/sean-reid/relay/issues/402)) ([44b6bb3](https://github.com/sean-reid/relay/commit/44b6bb3b98af836c578c0a0d11665193521ac108))
* keep per-repository notes, with agentctl notes to manage them ([#421](https://github.com/sean-reid/relay/issues/421)) ([fcb215d](https://github.com/sean-reid/relay/commit/fcb215d82abbc1d5f6eb3b346458e6f88da22ae2))
* read a repository's notes into handoffs and propose new ones ([#432](https://github.com/sean-reid/relay/issues/432)) ([b8df6b3](https://github.com/sean-reid/relay/commit/b8df6b324bec807b90f840d2cc1b39a55cad157d))
* reopen a carried task when its dependencies changed ([#415](https://github.com/sean-reid/relay/issues/415)) ([a2e2267](https://github.com/sean-reid/relay/commit/a2e2267125a58b36da8e11e7a8057e8afb5eca9f))
* show each task's chance of passing before submit and on the dashboard ([#417](https://github.com/sean-reid/relay/issues/417)) ([5d889a9](https://github.com/sean-reid/relay/commit/5d889a9628330ef2831bbfaa60fe4d91e3ca001a))
* split a code task that is too big into planned sub-tasks ([#411](https://github.com/sean-reid/relay/issues/411)) ([e8291a0](https://github.com/sean-reid/relay/commit/e8291a0269333b05d7e65402196f9d5c2f1a7c33))
* split a proof task into lemmas and a join ([#430](https://github.com/sean-reid/relay/issues/430)) ([8983341](https://github.com/sean-reid/relay/commit/89833412f59601d7ef13ec8e08fbba789884c25f))
* trace each requirement to the checks that enforce it ([#399](https://github.com/sean-reid/relay/issues/399)) ([f6a8f8e](https://github.com/sean-reid/relay/commit/f6a8f8e0eb45a8d2e81353495ef1f4a00934151f))
* try proofs of each statement and its negation in vet ([#429](https://github.com/sean-reid/relay/issues/429)) ([532f182](https://github.com/sean-reid/relay/commit/532f182c2d2d5ff4613827dedd3e5b027dfbd579))
* **worker:** say when a task is too big and plan its split ([#418](https://github.com/sean-reid/relay/issues/418)) ([6b8c86a](https://github.com/sean-reid/relay/commit/6b8c86ac2109e68b0e3f54651a5d9a97e05dd07e))


### Bug Fixes

* report a Lean target read or export killed by the memory limit ([#408](https://github.com/sean-reid/relay/issues/408)) ([a0de43c](https://github.com/sean-reid/relay/commit/a0de43c290c477fa7d77f3c0cf878e3b8abfb812))
* tell a Lean build killed by the memory limit from a compile failure without Docker's flag ([#404](https://github.com/sean-reid/relay/issues/404)) ([344473c](https://github.com/sean-reid/relay/commit/344473cfdfd99eb772a9280901c8c947b888c084))

## [0.10.0](https://github.com/sean-reid/relay/compare/v0.9.0...v0.10.0) (2026-12-13)


### Features

* add the ops@1 environment for shell and workflow checks ([#353](https://github.com/sean-reid/relay/issues/353)) ([1deceb2](https://github.com/sean-reid/relay/commit/1deceb2607f0ddf95a6efeb35e5474109dfa648e))
* add the tofu@1 environment for OpenTofu checks ([#363](https://github.com/sean-reid/relay/issues/363)) ([747860a](https://github.com/sean-reid/relay/commit/747860a36fb17e75860f46b1e841450f22939c22))
* **cli:** estimate a run's likely cost from past runs ([#397](https://github.com/sean-reid/relay/issues/397)) ([1e6aae9](https://github.com/sean-reid/relay/commit/1e6aae95c45987603fa9c91f0a07ad3c2d4c47b7))
* **cloud:** choose the worker's instance type and data volume size ([#333](https://github.com/sean-reid/relay/issues/333)) ([96ad226](https://github.com/sean-reid/relay/commit/96ad226f8acb8b69221bc294962d2e267d0046cd))
* **cloud:** serve the dashboard on your own host name ([#331](https://github.com/sean-reid/relay/issues/331)) ([ceb5500](https://github.com/sean-reid/relay/commit/ceb55007858987ec9cbf9e91dbed9bb8e81f5221))
* **cloud:** set the routing advice repositories from up and update ([#367](https://github.com/sean-reid/relay/issues/367)) ([69af813](https://github.com/sean-reid/relay/commit/69af813c5418f7e4f89d69740d03032c0f954126))
* **domain:** fingerprint checks and tasks by what decides acceptance ([#389](https://github.com/sean-reid/relay/issues/389)) ([36c511b](https://github.com/sean-reid/relay/commit/36c511ba05f48ed002f76e8f56de53b729ad2191))
* hold a reproduction check to the failure it was written for ([#388](https://github.com/sean-reid/relay/issues/388)) ([2548324](https://github.com/sean-reid/relay/commit/2548324f0f41cd7d4aa443eceed5826acba19b47))
* install locked tofu providers before a run ([#366](https://github.com/sean-reid/relay/issues/366)) ([82dd8fa](https://github.com/sean-reid/relay/commit/82dd8fac8b73b257f210dd258db68ac4d45afb6d))
* **store:** keep a bundle of each accepted task's commit ([#395](https://github.com/sean-reid/relay/issues/395)) ([de4c222](https://github.com/sean-reid/relay/commit/de4c2225152c0775934ff2934f341af513b2c838))
* try each check against trivial wrong implementations ([#396](https://github.com/sean-reid/relay/issues/396)) ([2feabee](https://github.com/sean-reid/relay/commit/2feabee5df18c1cd70727a1fd236f03750e069d7))


### Bug Fixes

* close the handoff gaps a fresh agent hit ([#352](https://github.com/sean-reid/relay/issues/352)) ([852ed82](https://github.com/sean-reid/relay/commit/852ed8238918f6ce9810411df11094773d6b6cbd))
* **cloud:** name the CNAME to change and check the DNS record in status ([#347](https://github.com/sean-reid/relay/issues/347)) ([4f9c8be](https://github.com/sean-reid/relay/commit/4f9c8be362f7d25d0bd467b35f335b24e07ace18))
* **controller:** accept a reset as the end of a proxy tunnel in tests ([#357](https://github.com/sean-reid/relay/issues/357)) ([aff4166](https://github.com/sean-reid/relay/commit/aff41667a169ebe9718f1a2b5bfdf92c5240cfef))
* **controller:** refuse a check's tree copy that cannot fit and record what it took ([#373](https://github.com/sean-reid/relay/issues/373)) ([c4b5b4d](https://github.com/sean-reid/relay/commit/c4b5b4d5b04a89b8963ef3cdb3512340c1370f94))
* **controller:** refuse proofs that raise their own compile limits ([#371](https://github.com/sean-reid/relay/issues/371)) ([0adf712](https://github.com/sean-reid/relay/commit/0adf712d384e585b631df808b3fccb82d4fb53c6))
* **controller:** report a Lean build killed by the memory limit on Linux ([#390](https://github.com/sean-reid/relay/issues/390)) ([6191b4d](https://github.com/sean-reid/relay/commit/6191b4d0f070afd13922fc861a435ffb0a39ffe0))
* **controller:** state the tree limits in the tofu note ([#369](https://github.com/sean-reid/relay/issues/369)) ([39d2fd6](https://github.com/sean-reid/relay/commit/39d2fd6ca034584f0807846ec188560398831fc6))
* **deps:** clear the open Dependabot security alerts ([#346](https://github.com/sean-reid/relay/issues/346)) ([9723606](https://github.com/sean-reid/relay/commit/9723606a238e75774085c97d152a91a7206161eb))
* keep a failed request's notice until the view changes ([#362](https://github.com/sean-reid/relay/issues/362)) ([eba38f2](https://github.com/sean-reid/relay/commit/eba38f298589ea27c7c5e086ca8e5483d38aabe0))
* show damaged runs, report unreadable requests and refuse unsafe cancels ([#348](https://github.com/sean-reid/relay/issues/348)) ([b952460](https://github.com/sean-reid/relay/commit/b95246098f43fdf83dd1e9424d5a0a5fde1afae4))
* show each lifted option's explanation beside its button ([#365](https://github.com/sean-reid/relay/issues/365)) ([4500e76](https://github.com/sean-reid/relay/commit/4500e766e654c25f1db251724d64ca622e7155ff))
* **worker:** label the sandboxes a one-shot run builds ([#359](https://github.com/sean-reid/relay/issues/359)) ([8eb6dda](https://github.com/sean-reid/relay/commit/8eb6ddac93cc8ff987a1e74e067dd548e6de6331))

## [0.9.0](https://github.com/sean-reid/relay/compare/v0.8.0...v0.9.0) (2026-12-10)


### Features

* add a landing page at seanre.id/relay ([#254](https://github.com/sean-reid/relay/issues/254)) ([5150220](https://github.com/sean-reid/relay/commit/5150220a7479b317cbb83b890a0d0e1e35aebd95))
* add a share image to the site ([#258](https://github.com/sean-reid/relay/issues/258)) ([4f58a85](https://github.com/sean-reid/relay/commit/4f58a85408ed6c195ec4e8513f0fe69d5c05caf1))
* add relay-cloud up, which sets relay up in an AWS account ([#269](https://github.com/sean-reid/relay/issues/269)) ([eef7401](https://github.com/sean-reid/relay/commit/eef74018af304e16ad863b05d60bc0d68fd5cbac))
* **cli:** protect every pytest config file by default ([#284](https://github.com/sean-reid/relay/issues/284)) ([4c159dd](https://github.com/sean-reid/relay/commit/4c159dd92e8cbd7da339c0b18d47f5c974c5ed5e))
* **cloud:** add relay-cloud down ([#305](https://github.com/sean-reid/relay/issues/305)) ([36225a2](https://github.com/sean-reid/relay/commit/36225a2c43c913d57fc4319d873db4cf7897699a))
* **cloud:** add relay-cloud status ([#295](https://github.com/sean-reid/relay/issues/295)) ([9638a00](https://github.com/sean-reid/relay/commit/9638a00cd356a458a1ff34258552d04228a77e9b))
* **cloud:** add relay-cloud update ([#303](https://github.com/sean-reid/relay/issues/303)) ([4ad259d](https://github.com/sean-reid/relay/commit/4ad259d22a0a70ee5fd309b49865af9c5a2b11a4))
* **cloud:** make relay's GitHub App from a manifest ([#287](https://github.com/sean-reid/relay/issues/287)) ([ff6e48d](https://github.com/sean-reid/relay/commit/ff6e48df50616129f59a65b790f2040130bff617))
* **cloud:** remove an install from your own Terraform stack ([#307](https://github.com/sean-reid/relay/issues/307)) ([7caf738](https://github.com/sean-reid/relay/commit/7caf738537abd528b4b6d1c7cd7c546db8491b5b))
* **cloud:** run relay in an existing Terraform stack ([#306](https://github.com/sean-reid/relay/issues/306)) ([c61bc38](https://github.com/sean-reid/relay/commit/c61bc38bed4cd086b2483f5703dbd4644d7d7056))
* **cloud:** set up the GitHub App in up ([#292](https://github.com/sean-reid/relay/issues/292)) ([048fa3f](https://github.com/sean-reid/relay/commit/048fa3f5645db513ca6c4e48e425143faa652589))
* **cloud:** set up the worker machine and its provider key in up ([#289](https://github.com/sean-reid/relay/issues/289)) ([f8c2000](https://github.com/sean-reid/relay/commit/f8c20006a64a88506c8ab542746252be002ce291))
* **cloud:** wait for the worker's first sign of life in up ([#291](https://github.com/sean-reid/relay/issues/291)) ([0639bc5](https://github.com/sean-reid/relay/commit/0639bc59afee0e518abecaf5c71acd3136facef4))
* **controller:** don't run an unchanged Lean proof again in the combined check ([#280](https://github.com/sean-reid/relay/issues/280)) ([58a1269](https://github.com/sean-reid/relay/commit/58a126902d208837859532042262d0e807b563ce))
* **controller:** record what each Lean verification read ([#279](https://github.com/sean-reid/relay/issues/279)) ([e70816d](https://github.com/sean-reid/relay/commit/e70816d4c39b7753e981f10d04655a8e35a0af44))
* **controller:** warn when a Node or Cargo test report is incomplete ([#283](https://github.com/sean-reid/relay/issues/283)) ([458eee7](https://github.com/sean-reid/relay/commit/458eee729b68fae172096825e581d79b207f7184))
* **domain:** add an optional input digest to check records ([#274](https://github.com/sean-reid/relay/issues/274)) ([a2be2d1](https://github.com/sean-reid/relay/commit/a2be2d16f1c252ec13729e8034b8aed4161e618d))
* install a project's dependencies from its committed lock ([#318](https://github.com/sean-reid/relay/issues/318)) ([504eaff](https://github.com/sean-reid/relay/commit/504eaff0df77b1d3d85459b5ded07446de92bf00))
* list the tests each check should run in prove ([#266](https://github.com/sean-reid/relay/issues/266)) ([b03fbf3](https://github.com/sean-reid/relay/commit/b03fbf38b1bef53606400f82c222f86fd7141770))
* **publish:** write a short pull request with the owner's title and description ([#285](https://github.com/sean-reid/relay/issues/285)) ([088f5a8](https://github.com/sean-reid/relay/commit/088f5a815633fb51a7567e1c667050327a9a13a6))
* run prove's checks in the worker's container images ([#260](https://github.com/sean-reid/relay/issues/260)) ([a90ac24](https://github.com/sean-reid/relay/commit/a90ac247be310b13b143f250f424f77277dbb9f1))
* ship the handoff skill and start the README with it ([#255](https://github.com/sean-reid/relay/issues/255)) ([d857df4](https://github.com/sean-reid/relay/commit/d857df490fc56b22b1dd0ed094c16299b32414d3))
* **site:** show one readable screenshot on phones ([#282](https://github.com/sean-reid/relay/issues/282)) ([abba392](https://github.com/sean-reid/relay/commit/abba392d46eb863c4588657a5e827b3b53d823ca))
* warn when a passed check has no complete test report ([#270](https://github.com/sean-reid/relay/issues/270)) ([a5f4954](https://github.com/sean-reid/relay/commit/a5f49543821936ec8c289fe3157b6dff8696475c))
* warn when a passed pytest check never finished its session ([#271](https://github.com/sean-reid/relay/issues/271)) ([6ac420d](https://github.com/sean-reid/relay/commit/6ac420d953afe6bca6174af40095ba08f7da6976))


### Bug Fixes

* cap the worker's build cache by size and drop the daily prune timer ([#250](https://github.com/sean-reid/relay/issues/250)) ([57c458d](https://github.com/sean-reid/relay/commit/57c458de975368b62b78babaf978ae5451fccd70))
* check a finished result even when the budget ran out ([#268](https://github.com/sean-reid/relay/issues/268)) ([20a3c41](https://github.com/sean-reid/relay/commit/20a3c4188b8e2d07338e859a540698d2955670c1))
* **cloud:** make a forced stop of OpenTofu always work ([#308](https://github.com/sean-reid/relay/issues/308)) ([4c89c24](https://github.com/sean-reid/relay/commit/4c89c246f089b0457a7ade7d11edda61ccd83546))
* **cloud:** make update work on a slow connection ([#309](https://github.com/sean-reid/relay/issues/309)) ([8bc5e45](https://github.com/sean-reid/relay/commit/8bc5e45cd70beb1c9d5dfd34fd44f231b5214e53))
* **cloud:** say how to sign in at the end of up ([#315](https://github.com/sean-reid/relay/issues/315)) ([d1f09d4](https://github.com/sean-reid/relay/commit/d1f09d45895556d6dec72e3bb1bc4287ea2e2c7c))
* **cloud:** show a failed worker update in status ([#311](https://github.com/sean-reid/relay/issues/311)) ([476f5e2](https://github.com/sean-reid/relay/commit/476f5e22e9a509e72cfea8e9a4d8a24e873d7bd4))
* **controller:** cap each sandbox at what the machine can give ([#325](https://github.com/sean-reid/relay/issues/325)) ([89a0554](https://github.com/sean-reid/relay/commit/89a0554d82621a97177d1e5778de96d5a9b33863))
* **controller:** fail a check whose test report is incomplete where no honest run ends so ([#324](https://github.com/sean-reid/relay/issues/324)) ([45ae8da](https://github.com/sean-reid/relay/commit/45ae8da8d93d9b2bd3a2ea6a481e4eacc8535e2e))
* **controller:** remove a container whose create was interrupted ([#304](https://github.com/sean-reid/relay/issues/304)) ([8582a29](https://github.com/sean-reid/relay/commit/8582a2922b5e578d3fb0bff0e41ca3a0475e66d4))
* **controller:** try a stuck publish at once after a restart ([#298](https://github.com/sean-reid/relay/issues/298)) ([70da881](https://github.com/sean-reid/relay/commit/70da881cdc0356deef1f89f6fee8324afed49c43))
* **domain:** allow the small model 32,000 output tokens a reply ([#293](https://github.com/sean-reid/relay/issues/293)) ([c60affd](https://github.com/sean-reid/relay/commit/c60affdb655a4708f7438d0c2e9337d15a96946f))
* hide matched text when a custom held-out check fails ([#275](https://github.com/sean-reid/relay/issues/275)) ([9212028](https://github.com/sean-reid/relay/commit/9212028d00ca16848cac2a63ce34335f2fce3a3c))
* hold runs only when the provider refuses the key itself ([#319](https://github.com/sean-reid/relay/issues/319)) ([f8e4c3f](https://github.com/sean-reid/relay/commit/f8e4c3f470eb8aa8321d71db5ebaeeee460c9518))
* **lean:** accept proofs of statements that use private declarations ([#301](https://github.com/sean-reid/relay/issues/301)) ([3b8738c](https://github.com/sean-reid/relay/commit/3b8738c91b3d0bb591fda5e4732e3980199238fc))
* **lean:** check the exact theorem a task names, by its full name ([#323](https://github.com/sean-reid/relay/issues/323)) ([fdfb359](https://github.com/sean-reid/relay/commit/fdfb359c933be856eb6b801ae30cc479f4f80320))
* **lean:** give the proof checker the same stack on every machine ([#302](https://github.com/sean-reid/relay/issues/302)) ([359aa50](https://github.com/sean-reid/relay/commit/359aa504e66fc2d2f681074c9e902d65d9860170))
* let a proof raise Lean's own limits again ([#256](https://github.com/sean-reid/relay/issues/256)) ([2974082](https://github.com/sean-reid/relay/commit/2974082e555cb72a546821da2b0d555f6c93a465))
* never blame the candidate for a setup the kernel killed ([#273](https://github.com/sean-reid/relay/issues/273)) ([e2481e2](https://github.com/sean-reid/relay/commit/e2481e2624ea0b4a04f2d0add824a4b722f91d70))
* **publish:** don't open a pull request for a cancelled run ([#286](https://github.com/sean-reid/relay/issues/286)) ([d85eebc](https://github.com/sean-reid/relay/commit/d85eebcc1d76dda10ebbde32e1b50cd4f3d9aeea))
* **publish:** keep a run's pull request under GitHub's size limit ([#276](https://github.com/sean-reid/relay/issues/276)) ([b8db1ab](https://github.com/sean-reid/relay/commit/b8db1ab444a2f0fbe1344f4f1d3efeea92354106))
* **publish:** say why GitHub refused a push for good ([#290](https://github.com/sean-reid/relay/issues/290)) ([d7462d3](https://github.com/sean-reid/relay/commit/d7462d3d4cb902ad594ff66527abf3e389c4e2e7))
* raise the standard route's output maximum to 32,000 tokens ([#246](https://github.com/sean-reid/relay/issues/246)) ([451d6df](https://github.com/sean-reid/relay/commit/451d6df51010bbeb28702089b1fe7c3cea1333eb))
* recover a hung power-off and resend a lost stopped notice ([#257](https://github.com/sean-reid/relay/issues/257)) ([338a8e8](https://github.com/sean-reid/relay/commit/338a8e8a063f4bbe09b278cec48aec4aa9c50b3b))
* refuse a proof that lifts Lean's own limits before it builds ([#252](https://github.com/sean-reid/relay/issues/252)) ([dc42ad9](https://github.com/sean-reid/relay/commit/dc42ad9da34bd99e8034b43c8c0fc6397e21a948))
* refuse a task budget that can't pay for one request ([#253](https://github.com/sean-reid/relay/issues/253)) ([f3ec25e](https://github.com/sean-reid/relay/commit/f3ec25e6adc29f8e0f62badf5d06afed0d3245c8))
* say nothing changed when relay-cloud up is run again ([#278](https://github.com/sean-reid/relay/issues/278)) ([2396b73](https://github.com/sean-reid/relay/commit/2396b73746dfa622c34909f76a74fe098e32b3ac))
* say when the worker is starting, powering off or overdue ([#263](https://github.com/sean-reid/relay/issues/263)) ([56a8f62](https://github.com/sean-reid/relay/commit/56a8f625f70287a19a080846e5803605aada119a))
* settle a streamed request before its last chunk reaches the agent ([#251](https://github.com/sean-reid/relay/issues/251)) ([bf53c82](https://github.com/sean-reid/relay/commit/bf53c8245262d187a21736d9ed0f78f679980d91))
* show a failed held-out check only as declared test names ([#272](https://github.com/sean-reid/relay/issues/272)) ([1fd717c](https://github.com/sean-reid/relay/commit/1fd717ce418e6a1e259bf1757ba9030e0736e099))
* wait out a Docker or network outage and bound a refused key ([#262](https://github.com/sean-reid/relay/issues/262)) ([8f33007](https://github.com/sean-reid/relay/commit/8f33007cb7f2878827c76eaac41c59839a7cfd13))
* **worker:** keep an update from filling the disk ([#310](https://github.com/sean-reid/relay/issues/310)) ([c482ecb](https://github.com/sean-reid/relay/commit/c482ecb60b76e22b18788cc5ef27c6e7ceaca33b))
* **worker:** keep the attempt's gateway token from the model's shell ([#327](https://github.com/sean-reid/relay/issues/327)) ([7ad87f2](https://github.com/sean-reid/relay/commit/7ad87f2c63d3d1292608699c16a284825baaf13f))
* **worker:** show progress while images build ([#313](https://github.com/sean-reid/relay/issues/313)) ([30f8e04](https://github.com/sean-reid/relay/commit/30f8e045d0f7a86e5cd660f079ee133c070bd1b8))


### Performance

* **api:** count accepted attempts for the budget from the digests ([#300](https://github.com/sean-reid/relay/issues/300)) ([c680832](https://github.com/sean-reid/relay/commit/c6808325112161cedff5d56fe887b0e6b858cd12))
* **gateway:** look up the requests in flight by scope ([#296](https://github.com/sean-reid/relay/issues/296)) ([84c62a7](https://github.com/sean-reid/relay/commit/84c62a79d08d99d66b8ed6fe0c06d2f70ade56c9))
* **lean:** compile the trusted side once per check ([#328](https://github.com/sean-reid/relay/issues/328)) ([129249b](https://github.com/sean-reid/relay/commit/129249bd46927f28ae32f28c9aba334121d2df00))
* settle the budget's digests in one request and keep them across deploys ([#320](https://github.com/sean-reid/relay/issues/320)) ([7ebac50](https://github.com/sean-reid/relay/commit/7ebac50b5582aaa222f86ac42297d9e8b262b5dd))
* stop rereading all evidence for the budget, run detail and report ([#265](https://github.com/sean-reid/relay/issues/265)) ([e4a4292](https://github.com/sean-reid/relay/commit/e4a429276b765275a860880d940ec1f56db24143))
* submit a run in about half the time ([#267](https://github.com/sean-reid/relay/issues/267)) ([d8cb2e9](https://github.com/sean-reid/relay/commit/d8cb2e9c0fec6fa3c119672181a316b690f25ee0))

## [0.8.0](https://github.com/sean-reid/relay/compare/v0.7.0...v0.8.0) (2026-12-06)


### Features

* add a Go environment and language go in the init spec ([#227](https://github.com/sean-reid/relay/issues/227)) ([4010d2f](https://github.com/sean-reid/relay/commit/4010d2f1355b217b2e78762f9d3cbe5a412320da))
* add a Rust environment and language rust in the init spec ([#236](https://github.com/sean-reid/relay/issues/236)) ([bc95941](https://github.com/sean-reid/relay/commit/bc9594109840ee2bff46467f63bac6a9d4f15c98))
* add a TypeScript environment and language typescript in the init spec ([#243](https://github.com/sean-reid/relay/issues/243)) ([aa77a93](https://github.com/sean-reid/relay/commit/aa77a936bc623023b0c270e548274b82b16b1bd9))
* escalate a task whose own budget is spent on the first tier ([#234](https://github.com/sean-reid/relay/issues/234)) ([8b8abae](https://github.com/sean-reid/relay/commit/8b8abae43ede9f01d84a9014014bef64f0c1c9b8))
* let a Lean proof import modules of its own repository ([#241](https://github.com/sean-reid/relay/issues/241)) ([3383bf3](https://github.com/sean-reid/relay/commit/3383bf375388129097396e0bb21476495383d093))


### Bug Fixes

* make the review screen say whether its submit command can sign in ([#231](https://github.com/sean-reid/relay/issues/231)) ([30c02a5](https://github.com/sean-reid/relay/commit/30c02a5c29414d8d83a5e238265363f7addd936a))
* order a bundle's files by path string so prepare accepts ids that prefix each other ([#245](https://github.com/sean-reid/relay/issues/245)) ([21ac00a](https://github.com/sean-reid/relay/commit/21ac00a01f42c7cfc10dd112aa8ccc1197c5dee7))
* raise the Lean export limit to 768 MiB and stop blaming a proof for a full disk or a cut kernel run ([#235](https://github.com/sean-reid/relay/issues/235)) ([f3a48dd](https://github.com/sean-reid/relay/commit/f3a48dd0e140acf1a49e6220636ec70f39ee27ed))
* run every check on its own copy of the candidate tree ([#237](https://github.com/sean-reid/relay/issues/237)) ([211b8a9](https://github.com/sean-reid/relay/commit/211b8a948d2e9c57b68e25b97e469f69fbc5255d))
* stop a hung worker machine so the start path can bring it back ([#224](https://github.com/sean-reid/relay/issues/224)) ([c431823](https://github.com/sean-reid/relay/commit/c431823973e2fe7aaefd0a43d35a4ed6f18750cf))
* stop retrying a worker crash that ends the same way every time ([#239](https://github.com/sean-reid/relay/issues/239)) ([0c23867](https://github.com/sean-reid/relay/commit/0c238671cdc1ef0b8e3e5addc95c41485f4d4e3a))


### Performance

* read the budget and decisions in far fewer store calls and log each request's cost ([#230](https://github.com/sean-reid/relay/issues/230)) ([d10407d](https://github.com/sean-reid/relay/commit/d10407df13cad38bdbe292f7d953c850b741de37))

## [0.7.0](https://github.com/sean-reid/relay/compare/v0.6.0...v0.7.0) (2026-12-04)


### Features

* add a catch-all environment and document checks ([#208](https://github.com/sean-reid/relay/issues/208)) ([70cbda0](https://github.com/sean-reid/relay/commit/70cbda0e7e06e23f3416bb4fc009328388485ed6))
* add agentctl review, the confirmation screen before submit ([#197](https://github.com/sean-reid/relay/issues/197)) ([7dc6ca3](https://github.com/sean-reid/relay/commit/7dc6ca315dcbd6914fa02682da0935026836571e))
* ask for escalation in a spec and show it in the report and dashboard ([#217](https://github.com/sean-reid/relay/issues/217)) ([59d5b15](https://github.com/sean-reid/relay/commit/59d5b150f45fef6c3e111dfa0c410c12fe98646d))
* escalate a task to a dearer tier when its attempts run out ([#213](https://github.com/sean-reid/relay/issues/213)) ([53d3bd3](https://github.com/sean-reid/relay/commit/53d3bd3b6eb64d23b922b7d51e0c5764bf298b5f))
* let an environment declare variables for everything in its sandbox ([#188](https://github.com/sean-reid/relay/issues/188)) ([efc2d5e](https://github.com/sean-reid/relay/commit/efc2d5ee3393ebe916ea1ecc4bed8342127104ff))
* let the owner stop a task from any question ([#189](https://github.com/sean-reid/relay/issues/189)) ([789dde9](https://github.com/sean-reid/relay/commit/789dde996097b46382542db9b9d3afa46b0c3178))
* make the worker's data volume size a variable and grow its filesystem at boot ([#183](https://github.com/sean-reid/relay/issues/183)) ([bfef8af](https://github.com/sean-reid/relay/commit/bfef8af685349355f2a82809e10d1dfe318e3bb3))
* prove each check of a prepared handoff fails on its pinned commit ([#181](https://github.com/sean-reid/relay/issues/181)) ([19a4966](https://github.com/sean-reid/relay/commit/19a49660775624c2c191a4e8a48cbe80779a1dff))
* rate check strength, accept regression guards, and record how a handoff was scoped ([#190](https://github.com/sean-reid/relay/issues/190)) ([4852e21](https://github.com/sean-reid/relay/commit/4852e21588b2d7aefd0dce74e86b2c725f293263))
* record the route policy and rung of each attempt ([#205](https://github.com/sean-reid/relay/issues/205)) ([4d43cdc](https://github.com/sean-reid/relay/commit/4d43cdc3fc014430a3ca8d3f2c4382ab04e9fcbd))
* refuse checks nothing can run and warn on manifest fields nothing reads ([#176](https://github.com/sean-reid/relay/issues/176)) ([4964a61](https://github.com/sean-reid/relay/commit/4964a61649c9d23b22b8b5a96d6d5a5fdc02e731))
* store routing advice for each submitted run in shadow mode ([#170](https://github.com/sean-reid/relay/issues/170)) ([cec7cd2](https://github.com/sean-reid/relay/commit/cec7cd265cd06c037908fdc28539ecaf870e08dd))
* tell the worker what its sandbox has ([#215](https://github.com/sean-reid/relay/issues/215)) ([a68f5a2](https://github.com/sean-reid/relay/commit/a68f5a2fff2bed36b266c2f71691bd412591eb2a))


### Bug Fixes

* beat during start-up, record host update results, and mark the idle exit ([#192](https://github.com/sean-reid/relay/issues/192)) ([fae1819](https://github.com/sean-reid/relay/commit/fae181997caaaf30921b936b78d47736fc857a2f))
* bound a failing notice, raise one alarm per failed delivery, and cap forwarded notices ([#191](https://github.com/sean-reid/relay/issues/191)) ([09f0cf1](https://github.com/sean-reid/relay/commit/09f0cf1b10e1378c68c96c7f5b21ad5f9d5594e3))
* clear ended lifecycle alerts, bound a tick, and check the manifest against its index ([#187](https://github.com/sean-reid/relay/issues/187)) ([3bffc93](https://github.com/sean-reid/relay/commit/3bffc93334729cada49d23cf0da8c5ad5b0f6d9a))
* count a session that ends with no result as a failed attempt, not a crash ([#186](https://github.com/sean-reid/relay/issues/186)) ([724ba6b](https://github.com/sean-reid/relay/commit/724ba6bc6d504e9f4a7061cccc5dcdeb5fec151d))
* fail an attempt that cannot do its task instead of asking the owner ([#169](https://github.com/sean-reid/relay/issues/169)) ([a5cc46e](https://github.com/sean-reid/relay/commit/a5cc46eae768ba71443c73600077b8778763c3c2))
* gate submit on the ceiling and the proof, and refuse the wrong repository in prepare ([#207](https://github.com/sean-reid/relay/issues/207)) ([48bcbed](https://github.com/sean-reid/relay/commit/48bcbeddfe42f7fd25550d8403135e5a72e8633d))
* park a run the machine cannot read, and alert on dropped notices and failed host updates ([#219](https://github.com/sean-reid/relay/issues/219)) ([584bc31](https://github.com/sean-reid/relay/commit/584bc31a1e482ac8583a327d908439ff562b9bbb))
* raise the Lean export limit to 512 MiB and say which limit an export hit ([#211](https://github.com/sean-reid/relay/issues/211)) ([d46016e](https://github.com/sean-reid/relay/commit/d46016e9a55e519f0de4f1bd827a115c0e9f77e5))

## [0.6.0](https://github.com/sean-reid/relay/compare/v0.5.0...v0.6.0) (2026-12-02)


### Features

* add agentctl init to write a handoff from a short spec ([#162](https://github.com/sean-reid/relay/issues/162)) ([55418b2](https://github.com/sean-reid/relay/commit/55418b2d7beb8c920ffd8e55e4a5b6d0f3fadfc9))
* add next_work, whether any run has work now or when it will ([#123](https://github.com/sean-reid/relay/issues/123)) ([9cfd745](https://github.com/sean-reid/relay/commit/9cfd745bc8baf58cb6ca079c3db8f6bf89a2aefb))
* add the pull request calls a stacked landing needs ([#103](https://github.com/sean-reid/relay/issues/103)) ([3d2c1c2](https://github.com/sean-reid/relay/commit/3d2c1c27118def9a4c799d3a1374158153c007bc))
* add the store's lifecycle record ([#122](https://github.com/sean-reid/relay/issues/122)) ([bf2e688](https://github.com/sean-reid/relay/commit/bf2e688cd6e633a6f502a331bafccc0c8f474fd1))
* add the worker host's units and scripts ([#112](https://github.com/sean-reid/relay/issues/112)) ([c2ee8e7](https://github.com/sean-reid/relay/commit/c2ee8e70e4d619899d184bdac5e67a0eb9480767))
* add the worker machine and its lifecycle function to the platform ([#131](https://github.com/sean-reid/relay/issues/131)) ([c2dbbf2](https://github.com/sean-reid/relay/commit/c2dbbf24b2d47c1c6299bebff2da9b51d1180694))
* ask for a run to be paused, resumed or cancelled from the API and the CLI ([#88](https://github.com/sean-reid/relay/issues/88)) ([ec78721](https://github.com/sean-reid/relay/commit/ec7872125681c8503917a80bdfb318280d444dee))
* compose notifications, send them through Pushover and record what was sent ([#90](https://github.com/sean-reid/relay/issues/90)) ([f96038b](https://github.com/sean-reid/relay/commit/f96038b272dffb2f7aea1b0e8b18ca2feb4503d9))
* deploy the dashboard and the API from CI after a merge to main ([#124](https://github.com/sean-reid/relay/issues/124)) ([0e81701](https://github.com/sean-reid/relay/commit/0e81701d129124b3971a3624a96c5114f28a3598))
* exit the worker loop when idle and leave a sleep record ([#142](https://github.com/sean-reid/relay/issues/142)) ([9354558](https://github.com/sean-reid/relay/commit/93545585059329a1c6e551338f2f95f5802e8887))
* give the worker machine its own narrower role ([#141](https://github.com/sean-reid/relay/issues/141)) ([4d6e35b](https://github.com/sean-reid/relay/commit/4d6e35ba6e623ab7e6f63172ba67c4bd0a84b968))
* hold the worker loop at the month's limit and while the provider is away ([#98](https://github.com/sean-reid/relay/issues/98)) ([c977ccf](https://github.com/sean-reid/relay/commit/c977ccfd5ef5e800f08a7f48a1d3b9869fb65a58))
* issue the worker's GitHub tokens from a function that holds the key ([#151](https://github.com/sean-reid/relay/issues/151)) ([8a85ca2](https://github.com/sean-reid/relay/commit/8a85ca2601bb83a8a511ef8995c444028e72abcf))
* land a run's milestones one step at a time ([#107](https://github.com/sean-reid/relay/issues/107)) ([e0f248c](https://github.com/sean-reid/relay/commit/e0f248c8f15269143dc98cf1b86b8eb6a69f65d9))
* let a milestone fail or be rebuilt, and name its branches ([#82](https://github.com/sean-reid/relay/issues/82)) ([456625c](https://github.com/sean-reid/relay/commit/456625c571b0468aee7bf9642cf1b38b494aed59))
* let a task's route policy choose the small or the top tier ([#153](https://github.com/sean-reid/relay/issues/153)) ([873461b](https://github.com/sean-reid/relay/commit/873461b25de369436da36d1c8b3f95f9655249bf))
* let agentctl init write held-out files and Lean proof tasks ([#167](https://github.com/sean-reid/relay/issues/167)) ([cb5f5da](https://github.com/sean-reid/relay/commit/cb5f5da94b33350992606f08175507cb7b8f8beb))
* let relay-worker run and loop play a script in place of a model ([#128](https://github.com/sean-reid/relay/issues/128)) ([dfe6d67](https://github.com/sean-reid/relay/commit/dfe6d67e64f32515d8211829d5668eacfb4e9920))
* lock a store so only one loop works it ([#119](https://github.com/sean-reid/relay/issues/119)) ([c819891](https://github.com/sean-reid/relay/commit/c8198911e7a8182b62b4d7f979c228b854e8da0c))
* pause, resume and cancel a run when its owner asks ([#92](https://github.com/sean-reid/relay/issues/92)) ([f735755](https://github.com/sean-reid/relay/commit/f735755830f654efaca3c65822675d54a703c770))
* pause, resume and cancel runs from the dashboard ([#96](https://github.com/sean-reid/relay/issues/96)) ([9191a99](https://github.com/sean-reid/relay/commit/9191a99175b1be503cecc3ca772d05b93cc0cd07))
* prune superseded sandbox images on the worker machine ([#168](https://github.com/sean-reid/relay/issues/168)) ([26c0244](https://github.com/sean-reid/relay/commit/26c02442203f93e266e925b7fbb6fb7a5f8da3ca))
* reach questions, answers and publish requests from agentctl through the API ([#166](https://github.com/sean-reid/relay/issues/166)) ([5ca3911](https://github.com/sean-reid/relay/commit/5ca39119af69fb2c4e70a06e8a8f747f4ab6dbb9))
* read the store alone into the views next_work takes ([#132](https://github.com/sean-reid/relay/issues/132)) ([a23fc4b](https://github.com/sean-reid/relay/commit/a23fc4b591f46d5abe5391592d349b4adb355b35))
* record pause, resume and cancel requests and leave held time out of deadlines ([#84](https://github.com/sean-reid/relay/issues/84)) ([217e4fd](https://github.com/sean-reid/relay/commit/217e4fd48e22179dcb0932fc2f9cc0feb1adab0f))
* recover a killed attempt's spend from a request journal ([#86](https://github.com/sean-reid/relay/issues/86)) ([f695448](https://github.com/sean-reid/relay/commit/f695448c2cebfda8312abbb54d4f97a6a9e52ad6))
* retry the combined check in enduring mode, and add loop holds and an orphan sweep ([#85](https://github.com/sean-reid/relay/issues/85)) ([bcdf733](https://github.com/sean-reid/relay/commit/bcdf733365b82361f7571b234b3f48f4f1377225))
* say when the month's limit holds the store ([#105](https://github.com/sean-reid/relay/issues/105)) ([453ec37](https://github.com/sean-reid/relay/commit/453ec374fe55513cdc12bbaa8c22b37d62692481))
* send the worker's phone notices through the owner topic ([#148](https://github.com/sean-reid/relay/issues/148)) ([b049c4a](https://github.com/sean-reid/relay/commit/b049c4a08ac54c6770127704031ddc82588b40a3))
* serve the dashboard on an optional custom domain ([#116](https://github.com/sean-reid/relay/issues/116)) ([8ef9ac7](https://github.com/sean-reid/relay/commit/8ef9ac7f40364523b4ec77f727f8ffbfe6b721f5))
* show what the worker is doing and ask its starter to look after a write ([#139](https://github.com/sean-reid/relay/issues/139)) ([f626390](https://github.com/sean-reid/relay/commit/f62639010668b0c3912c22e91b8981a1e6c6140c))
* start the worker machine when the store has work ([#140](https://github.com/sean-reid/relay/issues/140)) ([bce90e3](https://github.com/sean-reid/relay/commit/bce90e3dec5b105450d3abc1eceebbfce459614f))
* tell the owner's phone from relay-worker loop and when the month's limit holds ([#114](https://github.com/sean-reid/relay/issues/114)) ([e63dd3b](https://github.com/sean-reid/relay/commit/e63dd3be768e2a82a1d7bb7a519afca5c1b9ed4c))
* tell the owner's phone from the controller loop ([#100](https://github.com/sean-reid/relay/issues/100)) ([0f5d493](https://github.com/sean-reid/relay/commit/0f5d4939aba24821bdf9c038a77241fc6281d2ad))
* work every live run with relay-worker loop ([#94](https://github.com/sean-reid/relay/issues/94)) ([277faa7](https://github.com/sean-reid/relay/commit/277faa727777d00aa4275ac44ed6962dd3fb619e))
* write a heartbeat that says what the loop is doing, and watch it ([#110](https://github.com/sean-reid/relay/issues/110)) ([7c4185d](https://github.com/sean-reid/relay/commit/7c4185d3216eb5dcd114e83f4313e0ab06379f1d))


### Bug Fixes

* align the dashboard's header controls on phone widths ([#126](https://github.com/sean-reid/relay/issues/126)) ([4753344](https://github.com/sean-reid/relay/commit/47533444c9bf80e90b7b7b6b8819c925d906d37e))
* **ci:** let the deploy job fetch its Python ([#125](https://github.com/sean-reid/relay/issues/125)) ([567b931](https://github.com/sean-reid/relay/commit/567b931cf6eae05effe37aa8f2bac15c812712fb))
* **controller:** read a compressed reply from Pushover once ([#127](https://github.com/sean-reid/relay/issues/127)) ([b78d66d](https://github.com/sean-reid/relay/commit/b78d66d99ddf645946191d403e08d93a5c0dd577))
* **infra:** keep the worker instance when it is planned while stopped ([#147](https://github.com/sean-reid/relay/issues/147)) ([7067aff](https://github.com/sean-reid/relay/commit/7067affbc02123a8be9d933a28a5b813c7f97b92))
* **infra:** match the subject a repository with immutable subjects sends ([#130](https://github.com/sean-reid/relay/issues/130)) ([767db00](https://github.com/sean-reid/relay/commit/767db00e758ef09ab40af7678cefcf88120a030d))
* **lifecycle:** build the clients once for an execution environment ([#150](https://github.com/sean-reid/relay/issues/150)) ([bbd042e](https://github.com/sean-reid/relay/commit/bbd042e69eb759c5af9168f64d1b678c4b2c776d))
* lift options listed in a question's text into choices ([#165](https://github.com/sean-reid/relay/issues/165)) ([be23169](https://github.com/sean-reid/relay/commit/be2316962df4e4e7027f8f29ce98537bc521e811))
* start the metadata block and the timers on a first boot ([#159](https://github.com/sean-reid/relay/issues/159)) ([8ebf83d](https://github.com/sean-reid/relay/commit/8ebf83d59925e4edcd3629b91463927219f3ccc2))
* **store:** presign uploads for the region's S3 host ([#113](https://github.com/sean-reid/relay/issues/113)) ([72420ac](https://github.com/sean-reid/relay/commit/72420ac6666fd6862725e62659918df31fa7878a))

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
