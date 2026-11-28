import Lean
open Lean

/- Compares a candidate module with the trusted one and prints one fixed result per property.
Usage: lean --run Check.lean <trusted module> <candidate module> <allowed axiom>...
Explanations go to stderr; stdout carries only `property=value` lines. -/

/-- The axioms a result line may name; any other axiom is reported as `other`. -/
def named : List Name := [`sorryAx, `Lean.ofReduceBool, `Lean.trustCompiler]

/-- Axioms reachable from `root`, found by walking bodies and never reading the
per-module tables the candidate's own compile wrote. -/
def axiomsOf (env : Environment) (root : Name) : NameSet := Id.run do
  let mut seen : NameSet := {}
  let mut found : NameSet := {}
  let mut todo : Array Name := #[root]
  while h : todo.size > 0 do
    let c := todo.back
    todo := todo.pop
    if seen.contains c then continue
    seen := seen.insert c
    let uses (e : Expr) : Array Name := e.getUsedConstants
    match env.find? c with
    | some (.axiomInfo v) => found := found.insert c; todo := todo ++ uses v.type
    | some (.defnInfo v) => todo := todo ++ uses v.type ++ uses v.value
    | some (.thmInfo v) => todo := todo ++ uses v.type ++ uses v.value
    | some (.opaqueInfo v) => todo := todo ++ uses v.type ++ uses v.value
    | some (.ctorInfo v) => todo := todo ++ uses v.type
    | some (.recInfo v) => todo := todo ++ uses v.type
    | some (.inductInfo v) => todo := todo ++ uses v.type ++ v.ctors.toArray
    | some (.quotInfo _) | none => pure ()
  return found

unsafe def moduleData (mod : Name) : IO ModuleData := do
  let (data, _) ← readModuleData (← findOLean mod)
  return data

/-- The theorems of the trusted module whose proof is `sorry`: the statements to be proved. -/
def targets (env : Environment) (names : Array Name) : Array Name :=
  names.filter fun n =>
    match env.find? n with
    | some (.thmInfo v) => !n.isInternal && v.value.getUsedConstants.contains `sorryAx
    | _ => false

def report (key : String) (ok : Bool) (bad : String) (why : String) : IO Bool := do
  IO.println s!"{key}={if ok then "ok" else bad}"
  unless ok do IO.eprintln s!"  [{key}] {why}"
  return ok

def sameDecl (a b : ConstantInfo) : Bool :=
  a.type.eqv b.type && match a, b with
    | .defnInfo x, .defnInfo y => x.value.eqv y.value
    | .opaqueInfo x, .opaqueInfo y => x.value.eqv y.value
    | .thmInfo _, .thmInfo _ => true
    | .inductInfo _, .inductInfo _ => true
    | .axiomInfo _, .axiomInfo _ => true
    | _, _ => false

unsafe def run (trusted cand : Name) (allowed : List Name) : IO UInt32 := do
  initSearchPath (← findSysroot) (← searchPathRef.get)
  let tData ← moduleData trusted
  let cData ← moduleData cand
  let extra := cData.imports.filter fun i => !tData.imports.any (·.module == i.module)
  discard <| report "imports" extra.isEmpty "not_allowed" s!"imports beyond the trusted file's: {extra.map (·.module)}"
  let tenv ← importModules #[{ module := trusted }] {}
  let cenv ← importModules #[{ module := cand }] {}
  let wanted := targets tenv tData.constNames
  if wanted.isEmpty then
    IO.eprintln "  [targets] the trusted module has no theorem proved by sorry"
    return 2
  let mut kind := true
  let mut statement := true
  let mut bad : NameSet := {}
  for n in wanted do
    match tenv.find? n, cenv.find? n with
    | some t, some (.thmInfo c) =>
      unless t.levelParams == c.levelParams && t.type.eqv c.type do
        statement := false
        IO.eprintln s!"  [statement] {n}: type differs\n    trusted:   {t.type}\n    candidate: {c.type}"
      for a in axiomsOf cenv n do bad := bad.insert a
    | _, _ =>
      kind := false
      IO.eprintln s!"  [kind] {n} is missing or not a theorem in the candidate"
  let mut declarations := true
  for n in tData.constNames do
    if wanted.contains n || n.isInternal then continue
    match tenv.find? n, cenv.find? n with
    | some a, some b =>
      unless sameDecl a b do
        declarations := false
        IO.eprintln s!"  [declarations] {n} changed"
    | _, _ =>
      declarations := false
      IO.eprintln s!"  [declarations] {n} missing"
  discard <| report "kind" kind "not_a_theorem" "a target is not a theorem"
  discard <| report "statement" statement "changed" "a target's type changed"
  discard <| report "declarations" declarations "changed" "a trusted declaration changed"
  let offending := bad.toList.filter (!allowed.contains ·)
  let shown := offending.map fun a => if named.contains a then a.toString else "other"
  discard <| report "axioms" offending.isEmpty (",".intercalate (shown.eraseDups))
    s!"axioms outside the allowed list: {offending}"
  return 0

unsafe def main (args : List String) : IO UInt32 := do
  match args with
  | t :: c :: allowed => run t.toName c.toName (allowed.map String.toName)
  | _ => IO.eprintln "usage: Check <trusted module> <candidate module> <allowed axiom>..."; return 2
