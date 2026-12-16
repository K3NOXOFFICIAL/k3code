// Package safealloc bounds the sizes of backing arrays that are computed from
// lengths in data: a terminal frame, a scrollback line, an escape sequence's
// payload. An int addition or multiplication can wrap negative before make
// sees it, and make panics on a negative size (CodeQL's
// go/allocation-size-overflow). Len, Add and Mul clamp into [0, Max], a range
// no honest length can leave: Max elements of the largest cell here would be
// hundreds of gigabytes, so nothing that runs today changes behaviour.
package safealloc

import "math"

// Max is the largest element count a clamped size may take. It is
// math.MaxInt32: far above any allocation this program can make, far below
// the point where arithmetic on 64-bit ints wraps.
const Max = math.MaxInt32

// Len returns n clamped into [0, Max]. A negative n is a wrapped sum or a
// corrupt length and becomes 0, so the caller allocates nothing instead of
// panicking.
func Len(n int) int {
	return min(max(n, 0), Max)
}

// Add returns Len(a + b).
func Add(a, b int) int {
	return Len(a + b)
}

// Mul returns Len(a * b).
func Mul(a, b int) int {
	return Len(a * b)
}
