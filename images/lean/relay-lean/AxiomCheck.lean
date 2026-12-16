import Lean.Environment
import Lean.Util.FoldConsts
open Lean

def allowed : Array Name := #[`propext, `Classical.choice, `Quot.sound]

def reasons (data : ModuleData) : List String := Id.run do
  let mut found : List String := []
  for info in data.constants do
    if info matches .axiomInfo _ then
      if !allowed.contains info.name then found := "axiom" :: found
    if info.getUsedConstantsAsSet.contains ``sorryAx then found := "sorry" :: found
  return found.eraseDups

def parts (file : String) : IO (Array ModuleData) := do
  let path : System.FilePath := file
  let names := #[path, path.addExtension "server", path.addExtension "private"]
  if (← names[2]!.pathExists) then
    let all ← readModuleDataParts names
    return all.extract (all.size - 1) all.size |>.map (·.1)
  return #[(← readModuleData path).1]

def main (files : List String) : IO UInt32 := do
  for file in files do
    for data in ← parts file do
      for reason in reasons data do
        IO.println s!"{file} {reason}"
  return 0
