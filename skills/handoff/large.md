# Large work

For several parts that build on each other, such as a library with layers. The owner decides what the system does. You write the specification from those decisions, as files in the repo, and the workers build to it.

1. Write the interfaces and commit them. Each part gets its types, its function signatures and a doc comment that states every rule: what each call returns, which error comes first when two apply, what a failed call leaves unchanged, and every limit with its number. Ask the owner about anything the conversation left open. Commit a stub for each part that compiles and fails, and a few sample tests.
2. Split along the interfaces: one task per part, one directory per task. `depends_on` names only the parts whose working code it calls. A part that needs only another part's types can run beside it. The last task joins the parts, and its held-out check runs the whole system.
3. Keep a task to what one worker can write in pieces. One model reply has an output limit, and an attempt that passes it is rejected. In a five-part database the largest part, about 1,500 lines in six files, lost two attempts that way on the small tier, and the other four passed first time. Split such a part in two, or name its files in the brief and say to write them one at a time.
4. Keep the brief short. It says which task builds what, in which order, where the specification is, and the rules they all share. List the specification files as `context` of each task that needs them. Do not repeat the specification in the brief, or the two will disagree.
5. Hold out tests for each part and for the whole. Compare random operations with a simple model. Test both sides of every limit, and of every size the code has to store: a database whose tests had no name over 65,535 bytes passed them all and could not reopen its file after one.
6. Prove the tests are right before you spend money. A correct solution must pass and a wrong one must fail:
   - Write a reference solution outside the repo and run every held-out test against it. Never commit it.
   - Break the reference in one way per rule. Each broken copy must fail a test.
   - Give a fresh agent the specification and the held-out tests, without the reference, and ask which tests refuse code that obeys the specification. Fifty broken copies and four second solutions missed one such test, because they all shared a habit the specification did not ask for. The fresh reader found it.
7. Fix the specification, not only the test, when a reader and a test disagree. Then run prove again.
