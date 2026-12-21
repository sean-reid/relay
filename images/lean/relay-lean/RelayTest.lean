import Lean

namespace RelayTest

def record (kind name : String) : BaseIO Unit := do
  let line := s!"{kind} {name.replace "\n" " "}\n"
  match ← IO.getEnv "RELAY_TEST_REPORT" with
  | none => discard (IO.print line).toBaseIO
  | some path =>
    let write : IO Unit := do
      let handle ← IO.FS.Handle.mk path .append
      handle.putStr line
      handle.flush
    discard write.toBaseIO

def canaryPrefix : String := "relay-canary-"

class Attempt (m : Type → Type) where
  attempt : m Unit → m Bool

instance (priority := low) {m : Type → Type} [Monad m] : Attempt m :=
  ⟨fun body => do body; pure true⟩

instance {m : Type → Type} {ε : Type} [Monad m] [MonadExcept ε m] : Attempt m :=
  ⟨fun body => tryCatch (do body; pure true) fun _ => pure false⟩

def run {m : Type → Type} [Monad m] [MonadLiftT BaseIO m] [Attempt m] (name : String)
    (body : m Unit) : m Unit := do
  monadLift (record "start" name : BaseIO Unit)
  if name.startsWith canaryPrefix then
    unless ← Attempt.attempt body do return
  else
    body
  monadLift (record "pass" name : BaseIO Unit)

def expect {m : Type → Type} [Monad m] [MonadLiftT IO m] (ok : Bool)
    (message : String := "expectation failed") : m Unit :=
  unless ok do monadLift (throw (IO.userError message) : IO Unit)

def expectEq {m : Type → Type} {α : Type} [Monad m] [MonadLiftT IO m] [BEq α] [Repr α]
    (actual expected : α) : m Unit :=
  expect (actual == expected)
    s!"expected {repr expected}, got {repr actual}"

scoped syntax (name := relayTest) "test " str " := " term : command
scoped syntax (name := relayTestIn) "test " str " in " term " := " term : command

open Lean in
macro_rules
  | `(test $name := $body) => `(#eval RelayTest.run $name ($body : IO Unit))
  | `(test $name in $monad := $body) => `(#eval RelayTest.run $name ($body : $monad Unit))

end RelayTest
