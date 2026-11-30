import Mathlib

structure Pt where
  x : ℕ
  y : ℕ

def Pt.total (p : Pt) : ℕ := p.x + p.y

/-- The total of a point is the sum of its coordinates. -/
theorem pt_total (p : Pt) : p.total = p.x + p.y := by
  sorry
