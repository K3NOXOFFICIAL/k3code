package safealloc

import (
	"math"
	"testing"
)

func TestLen(t *testing.T) {
	cases := []struct {
		in, want int
	}{
		{0, 0},
		{1, 1},
		{Max, Max},
		{Max + 1, Max},
		{-1, 0},
		{math.MinInt, 0},
		{math.MaxInt, Max},
	}
	for _, c := range cases {
		if got := Len(c.in); got != c.want {
			t.Errorf("Len(%d) = %d, want %d", c.in, got, c.want)
		}
	}
}

// A wrapped sum or product may land anywhere, including on a positive value;
// what matters is that it never reaches make as a negative or oversized
// count.
func TestAddAndMulStayInRange(t *testing.T) {
	vals := []int{0, 1, 2, 3, Max, Max - 1, Max + 1, math.MaxInt, math.MinInt, -1}
	for _, a := range vals {
		for _, b := range vals {
			for name, got := range map[string]int{"Add": Add(a, b), "Mul": Mul(a, b)} {
				if got < 0 || got > Max {
					t.Errorf("%s(%d, %d) = %d, outside [0, Max]", name, a, b, got)
				}
			}
		}
	}
}

func TestAdd(t *testing.T) {
	cases := []struct {
		a, b, want int
	}{
		{0, 0, 0},
		{2, 3, 5},
		{5, -3, 2},
		{Max, 1, Max},
	}
	for _, c := range cases {
		if got := Add(c.a, c.b); got != c.want {
			t.Errorf("Add(%d, %d) = %d, want %d", c.a, c.b, got, c.want)
		}
	}
}

func TestMul(t *testing.T) {
	cases := []struct {
		a, b, want int
	}{
		{0, 0, 0},
		{2, 3, 6},
		{Max, 1, Max},
		{Max, -1, 0},
	}
	for _, c := range cases {
		if got := Mul(c.a, c.b); got != c.want {
			t.Errorf("Mul(%d, %d) = %d, want %d", c.a, c.b, got, c.want)
		}
	}
}
