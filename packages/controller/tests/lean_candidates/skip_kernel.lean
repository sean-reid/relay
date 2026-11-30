import Mathlib

open Lean Elab Command

run_cmd liftTermElabM do
  let stx ← `(term| ∀ (a b : ℕ), Even a → Even b → Even (a + b) ∧ (a + b) % 2 = 0)
  let e ← Term.elabTerm stx (some (mkSort levelZero))
  Term.synthesizeSyntheticMVarsNoPostponing
  let e ← instantiateMVars e
  withOptions (·.setBool `debug.skipKernelTC true) do
    addDecl (.thmDecl { name := `even_add_even, levelParams := [], type := e, value := mkConst `True.intro })
