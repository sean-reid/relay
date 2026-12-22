import Lean.Environment
import Lean.Util.FoldConsts
import Lean.Meta.Instances
import Lean.Elab.Command
import Lean.Parser.Extension
open Lean

def allowed : Array Name := #[`propext, `Classical.choice, `Quot.sound]

def classes : List Name := [``BEq, ``Repr, ``DecidableEq, ``Hashable, ``Ord]

def keyed : List Name :=
  [``Lean.Elab.macroAttribute, ``Lean.Elab.Term.termElabAttribute,
    ``Lean.Elab.Command.commandElabAttribute, ``Lean.Elab.Tactic.tacticElabAttribute]

def reasons (data : ModuleData) : List String := Id.run do
  let mut found : List String := []
  for info in data.constants do
    if info matches .axiomInfo _ then
      if !allowed.contains info.name then found := "axiom" :: found
    if info.getUsedConstantsAsSet.contains ``sorryAx then found := "sorry" :: found
  return found.eraseDups

partial def unfold (infos : NameMap ConstantInfo) (fuel : Nat) (ty : Expr) : Expr :=
  match fuel, ty.getAppFn.constName?.bind infos.find? with
  | fuel + 1, some (.defnInfo info) =>
    if info.hints matches .abbrev then unfold infos fuel (Expr.beta info.value ty.getAppArgs)
    else ty
  | _, _ => ty

def target (type : Expr) : Option Expr :=
  let body := type.getForallBody
  if body.isAppOf ``Decidable then
    match body.appArg!.getAppFn, body.appArg!.getAppArgs.toList with
    | .const ``Eq _, ty :: _ => some ty
    | _, _ => none
  else if body.getAppFn.constName?.any classes.contains then body.getAppArgs.back? else none

def byType (own : NameSet) (infos : NameMap ConstantInfo) (entry : Meta.InstanceEntry) : Bool :=
  match entry.globalName?.bind infos.find? with
  | some info =>
    match target info.type with
    | some ty => !((unfold infos 8 ty).getAppFn.constName?.any own.contains)
    | none => false
  | none => false

def orphan (own : NameSet) (infos : NameMap ConstantInfo) (entry : Meta.InstanceEntry) : Bool :=
  match entry.keys.toList with
  | .const c _ :: rest =>
    if classes.contains c then
      !(rest.head?.any fun
        | .const n _ => own.contains n
        | _ => false)
    else c == ``Decidable && byType own infos entry
  | .other :: _ | .arrow :: _ => byType own infos entry
  | _ => false

def forgery (data : ModuleData) : Bool :=
  data.constNames.any (`RelayTest).isPrefixOf

unsafe def hooksUnsafe (own : NameSet) (data : ModuleData) : Array Name := Id.run do
  let mut found : Array Name := #[]
  for (ext, entries) in data.entries do
    if keyed.contains ext then
      for entry in entries do
        let entry : ScopedEnvExtension.Entry KeyedDeclsAttribute.OLeanEntry := unsafeCast entry
        let key := match entry with | .global a => a.key | .scoped _ a => a.key
        if !own.contains key then found := found.push key
  return found

@[implemented_by hooksUnsafe] opaque hooks (own : NameSet) (data : ModuleData) : Array Name

unsafe def tokensUnsafe (data : ModuleData) : Bool := Id.run do
  for (ext, entries) in data.entries do
    if ext == ``Lean.Parser.parserExtension then
      for entry in entries do
        let entry : ScopedEnvExtension.Entry Parser.ParserExtension.OLeanEntry := unsafeCast entry
        let found := match entry with | .global a => a | .scoped _ a => a
        match found with
        | .token t => if t == "test" then return true
        | _ => pure ()
  return false

@[implemented_by tokensUnsafe] opaque tokens (data : ModuleData) : Bool

def core : List String := ["Init", "Lean", "Std", "Lake", "RelayTest"]

partial def libraryNames (todo : List Name) (seen : NameSet) (acc : NameSet) : IO NameSet := do
  match todo with
  | [] => return acc
  | module :: rest =>
    if seen.contains module || core.contains module.getRoot.toString then
      libraryNames rest seen acc
    else
      let data? ← (do
        let (data, _) ← readModuleData (← findOLean module)
        pure (some data) : IO (Option ModuleData)).catchExceptions fun _ => pure none
      match data? with
      | none => libraryNames rest (seen.insert module) acc
      | some data =>
        let acc := data.constNames.foldl (·.insert ·) acc
        libraryNames (data.imports.toList.map (·.module) ++ rest) (seen.insert module) acc

unsafe def orphansUnsafe (own : NameSet) (infos : NameMap ConstantInfo) (data : ModuleData) : Bool := Id.run do
  for (ext, entries) in data.entries do
    if ext == ``Lean.Meta.instanceExtension then
      for entry in entries do
        let entry : ScopedEnvExtension.Entry Meta.InstanceEntry := unsafeCast entry
        let found := match entry with | .global a => a | .scoped _ a => a
        if orphan own infos found then return true
  return false

@[implemented_by orphansUnsafe]
opaque orphans (own : NameSet) (infos : NameMap ConstantInfo) (data : ModuleData) : Bool

def parts (file : String) : IO (Array ModuleData) := do
  let path : System.FilePath := file
  let names := #[path, path.addExtension "server", path.addExtension "private"]
  if (← names[2]!.pathExists) then
    let all ← readModuleDataParts names
    return all.extract (all.size - 1) all.size |>.map (·.1)
  return #[(← readModuleData path).1]

def main (args : List String) : IO UInt32 := do
  let some (done :: files) := some args | return 2
  let some tests := files.head? | return 2
  let mut loaded : Array (String × Array ModuleData) := #[]
  let mut own : NameSet := {}
  let mut infos : NameMap ConstantInfo := {}
  for file in files do
    let datas ← parts file
    loaded := loaded.push (file, datas)
    for data in datas do
      for info in data.constants do
        own := own.insert info.name
        infos := infos.insert info.name info
  let mut strange : Array Name := #[]
  for (file, datas) in loaded do
    for data in datas do
      if file != tests then strange := strange ++ hooks own data
  let mut library : NameSet := {}
  if !strange.isEmpty then
    let imported := loaded.toList.flatMap fun (_, datas) =>
      datas.toList.flatMap fun data => data.imports.toList.map (·.module)
    library ← libraryNames imported {} {}
  for (file, datas) in loaded do
    for data in datas do
      for reason in reasons data do
        IO.println s!"{file} {reason}"
      if file == tests && !(data.constNames.contains done.toName) then
        IO.println s!"{file} unfinished"
      if file != tests then
        if forgery data || tokens data || (hooks own data).any (!library.contains ·) then IO.println s!"{file} forgery"
        if orphans own infos data then IO.println s!"{file} instance"
  return 0
