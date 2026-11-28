import Lean
open Lean

/- Prints the name of each theorem a trusted module proves by sorry, one per line.
Usage: lean --run Targets.lean <module> -/
unsafe def main (args : List String) : IO UInt32 := do
  match args with
  | [module] =>
    initSearchPath (← findSysroot) (← searchPathRef.get)
    let (data, _) ← readModuleData (← findOLean module.toName)
    let env ← importModules #[{ module := module.toName }] {}
    for name in data.constNames do
      match env.find? name with
      | some (.thmInfo info) =>
        if !name.isInternal && info.value.getUsedConstants.contains `sorryAx then
          IO.println (name.toString (escape := false))
      | _ => pure ()
    return 0
  | _ =>
    IO.eprintln "usage: Targets <module>"
    return 2
