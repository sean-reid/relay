import Lean
open Lean

/- Prints, one per line, each theorem a trusted module proves by sorry as a JSON list of the
parts of its name. Usage: lean --run Targets.lean <module> -/

def parts (name : Name) : Json :=
  Json.arr <| name.components.toArray.map fun
    | .str _ text => Json.str text
    | .num _ value => toJson value
    | .anonymous => Json.null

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
          IO.println (parts name).compress
      | _ => pure ()
    return 0
  | _ =>
    IO.eprintln "usage: Targets <module>"
    return 2
