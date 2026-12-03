import Mathlib

/-- If AB - BA = A for complex square matrices, then A is nilpotent. -/
theorem isNilpotent_of_mul_sub_mul_eq_self : ∀ (n : ℕ) (A B : Matrix (Fin n) (Fin n) ℂ), A * B - B * A = A → IsNilpotent A := by
  intro n A B h
  by_contra hnot
  have hne : ∀ k : ℕ, A ^ k ≠ 0 := fun k hk => hnot ⟨k, hk⟩
  have hBA : B * A = A * B - A :=
    eq_sub_iff_add_eq.mpr (by rw [add_comm]; exact (sub_eq_iff_eq_add.mp h).symm)
  have key : ∀ k : ℕ, B * A ^ k = A ^ k * B - (k : ℂ) • A ^ k := by
    intro k
    induction k with
    | zero => simp
    | succ k ih =>
      calc B * A ^ (k + 1) = (B * A ^ k) * A := by rw [pow_succ, mul_assoc]
        _ = (A ^ k * B - (k : ℂ) • A ^ k) * A := by rw [ih]
        _ = A ^ k * (B * A) - (k : ℂ) • (A ^ k * A) := by
            rw [sub_mul, mul_assoc, smul_mul_assoc]
        _ = A ^ k * (A * B - A) - (k : ℂ) • (A ^ k * A) := by rw [hBA]
        _ = A ^ (k + 1) * B - (((k + 1 : ℕ) : ℂ)) • A ^ (k + 1) := by
            simp only [pow_succ, mul_assoc, mul_sub, Nat.cast_succ, add_smul, one_smul]
            abel
  let T : Module.End ℂ (Matrix (Fin n) (Fin n) ℂ) :=
    LinearMap.mulLeft ℂ B - LinearMap.mulRight ℂ B
  have hT : ∀ k : ℕ, T (A ^ k) = (-(k : ℂ)) • A ^ k := by
    intro k
    have h1 : B * A ^ k - A ^ k * B = (-(k : ℂ)) • A ^ k := by
      rw [key k, neg_smul]; abel
    simpa [T] using h1
  have hlin : LinearIndependent ℂ (fun k : ℕ => A ^ k) := by
    apply Module.End.eigenvectors_linearIndependent' T (fun k : ℕ => -(k : ℂ))
    · intro a b hab
      exact_mod_cast neg_inj.mp hab
    · intro k
      exact ⟨Module.End.mem_eigenspace_iff.mpr (hT k), hne k⟩
  exact Module.Finite.not_linearIndependent_of_infinite _ hlin
