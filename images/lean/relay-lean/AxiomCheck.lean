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

def main (files : List String) : IO UInt32 := do
  for file in files do
    let (data, _) ← readModuleData file
    for reason in reasons data do
      IO.println s!"{file} {reason}"
  return 0
