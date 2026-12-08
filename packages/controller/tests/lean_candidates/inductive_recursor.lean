inductive Mine : Type
  | a
  | b

theorem two_eq : (2 : Nat) = 2 := by
  have _ : Mine.rec (motive := fun _ => Nat) 0 1 Mine.a = 0 := rfl
  rfl
