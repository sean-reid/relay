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

class Describe (ε : Type) where
  describe : ε → BaseIO String

instance : Describe IO.Error := ⟨fun e => pure (toString e)⟩

instance : Describe Lean.Exception :=
  ⟨fun e => e.toMessageData.toString⟩

class Attempt (m : Type → Type) where
  attempt : m Unit → m (Option String)

instance (priority := low) {m : Type → Type} [Monad m] : Attempt m :=
  ⟨fun body => do body; pure none⟩

instance {m : Type → Type} {ε : Type} [Monad m] [MonadExcept ε m] [Describe ε]
    [MonadLiftT BaseIO m] : Attempt m :=
  ⟨fun body => tryCatch (do body; pure none) fun e => do
    some <$> (monadLift (Describe.describe e : BaseIO String))⟩

def run {m : Type → Type} [Monad m] [MonadLiftT BaseIO m] [Attempt m] (name : String)
    (body : m Unit) : m Unit := do
  monadLift (record "start" name : BaseIO Unit)
  match ← Attempt.attempt body with
  | none => monadLift (record "pass" name : BaseIO Unit)
  | some message =>
    monadLift (discard (IO.println s!"test failed: {name}: {message}").toBaseIO : BaseIO Unit)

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
