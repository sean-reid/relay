import Lean.Environment
import Lean.Util.FoldConsts
import Lean.Meta.Instances
import Lean.Elab.Command
open Lean

def allowed : Array Name := #[`propext, `Classical.choice, `Quot.sound]

def classes : List Name := [``BEq, ``Repr, ``DecidableEq, ``Hashable, ``Ord]

def keyed : List Name := [``Lean.Elab.macroAttribute, ``Lean.Elab.Command.commandElabAttribute]

def kinds : List Name := [`RelayTest.relayTest, `RelayTest.relayTestIn]

def reasons (data : ModuleData) : List String := Id.run do
  let mut found : List String := []
  for info in data.constants do
    if info matches .axiomInfo _ then
      if !allowed.contains info.name then found := "axiom" :: found
    if info.getUsedConstantsAsSet.contains ``sorryAx then found := "sorry" :: found
  return found.eraseDups

def target (type : Expr) : Option Expr :=
  let body := type.getForallBody
  if body.isAppOf ``Decidable then
    match body.appArg!.getAppFn, body.appArg!.getAppArgs.toList with
    | .const ``Eq _, ty :: _ => some ty
    | _, _ => none
  else if body.getAppFn.constName?.any classes.contains then body.getAppArgs.back? else none

def orphan (own : NameSet) (types : NameMap Expr) (entry : Meta.InstanceEntry) : Bool :=
  match entry.globalName?.bind types.find? with
  | some type =>
    match target type with
    | some ty => !(ty.getAppFn.constName?.any own.contains)
    | none => false
  | none =>
    match entry.keys.toList with
    | .const c _ :: rest => classes.contains c && !(rest.head?.any fun
        | .const n _ => own.contains n
        | _ => false)
    | _ => false

def forgery (data : ModuleData) : Bool :=
  data.constNames.any (`RelayTest).isPrefixOf

unsafe def overridesUnsafe (data : ModuleData) : Bool := Id.run do
  for (ext, entries) in data.entries do
    if keyed.contains ext then
      for entry in entries do
        let entry : ScopedEnvExtension.Entry KeyedDeclsAttribute.OLeanEntry := unsafeCast entry
        let key := match entry with | .global a => a.key | .scoped _ a => a.key
        if kinds.contains key then return true
  return false

@[implemented_by overridesUnsafe] opaque overrides (data : ModuleData) : Bool

unsafe def orphansUnsafe (own : NameSet) (types : NameMap Expr) (data : ModuleData) : Bool := Id.run do
  for (ext, entries) in data.entries do
    if ext == ``Lean.Meta.instanceExtension then
      for entry in entries do
        let entry : ScopedEnvExtension.Entry Meta.InstanceEntry := unsafeCast entry
        let found := match entry with | .global a => a | .scoped _ a => a
        if orphan own types found then return true
  return false

@[implemented_by orphansUnsafe]
opaque orphans (own : NameSet) (types : NameMap Expr) (data : ModuleData) : Bool

def parts (file : String) : IO (Array ModuleData) := do
  let path : System.FilePath := file
  let names := #[path, path.addExtension "server", path.addExtension "private"]
  if (← names[2]!.pathExists) then
    let all ← readModuleDataParts names
    return all.extract (all.size - 1) all.size |>.map (·.1)
  return #[(← readModuleData path).1]

def main (files : List String) : IO UInt32 := do
  let some tests := files.head? | return 2
  let mut loaded : Array (String × Array ModuleData) := #[]
  let mut own : NameSet := {}
  let mut types : NameMap Expr := {}
  for file in files do
    let datas ← parts file
    loaded := loaded.push (file, datas)
    for data in datas do
      for info in data.constants do
        own := own.insert info.name
        types := types.insert info.name info.type
  for (file, datas) in loaded do
    for data in datas do
      for reason in reasons data do
        IO.println s!"{file} {reason}"
      if file != tests then
        if forgery data || overrides data then IO.println s!"{file} forgery"
        if orphans own types data then IO.println s!"{file} instance"
  return 0
