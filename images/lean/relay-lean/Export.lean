import Lean
import LeanExport.Basic

open Lean LeanExport

/- Writes the lean4export text of the named constants of a module and everything they depend on.
Usage: Export <module> <names.json>, where the file holds a list of names and each name is a
list of its parts, text or a number. A name the module lacks is skipped. -/

def nameOfParts (parts : Array Json) : Except String Name := do
  let mut name := Name.anonymous
  for part in parts do
    match part with
    | .str s => name := Name.str name s
    | .num n =>
      if n.exponent == 0 && n.mantissa >= 0 then
        name := Name.num name n.mantissa.toNat
      else
        throw "a name part is not a natural number"
    | _ => throw "a name part is neither text nor a number"
  return name

def readNames (path : String) : IO (List Name) := do
  let json ← IO.ofExcept (Json.parse (← IO.FS.readFile path))
  let mut names : List Name := []
  for item in ← IO.ofExcept json.getArr? do
    names := (← IO.ofExcept (nameOfParts (← IO.ofExcept item.getArr?))) :: names
  return names.reverse

def main (args : List String) : IO UInt32 := do
  match args with
  | [module, path] =>
    initSearchPath (← findSysroot)
    let names ← readNames path
    let env ← importModules #[{ module := module.toName }] {}
    dumpEnv env (some names) ["--ignore-missing"]
    return 0
  | _ =>
    IO.eprintln "usage: Export <module> <names.json>"
    return 2
