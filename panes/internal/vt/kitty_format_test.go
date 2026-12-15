package vt_test

import (
	"testing"

	"github.com/Gaurav-Gosain/tuios/internal/vt"
)

// An f= value that does not fit KittyGraphicsFormat (a uint8) is dropped, not
// truncated: f=264 must not become f=8 and name a format the sender did not.
// A dropped value leaves the parser's default, which is f=32.
func TestKittyFormatOutOfRangeIsIgnored(t *testing.T) {
	cases := []struct {
		header string
		want   vt.KittyGraphicsFormat
	}{
		{"a=t,f=24,i=1", vt.KittyFormatRGB},
		{"a=t,f=32,i=1", vt.KittyFormatRGBA},
		{"a=t,f=100,i=1", vt.KittyFormatPNG},
		{"a=t,f=8,i=1", 8},
		{"a=t,f=256,i=1", vt.KittyFormatRGBA},
		{"a=t,f=264,i=1", vt.KittyFormatRGBA},
		{"a=t,f=-1,i=1", vt.KittyFormatRGBA},
		{"a=t,f=abc,i=1", vt.KittyFormatRGBA},
	}
	for _, c := range cases {
		cmd, err := vt.ParseKittyCommand([]byte(c.header))
		if err != nil {
			t.Fatalf("%q: %v", c.header, err)
		}
		if cmd.Format != c.want {
			t.Errorf("%q: Format = %d, want %d", c.header, cmd.Format, c.want)
		}
	}
}
