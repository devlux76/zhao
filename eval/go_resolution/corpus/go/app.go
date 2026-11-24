package main

import (
	"example.com/proj/helper"
	u "example.com/proj/util"
	d "example.com/proj/dupe"
	"fmt"
)

func local(x int) int { return x + 1 }

func caller(x int) int {
	y := local(x)
	z := helper.Double(y)
	q := u.Scale(z)
	_ = helper.hidden(q)
	_ = d.Twin(q)
	_ = fmt.Sprint(q)
	return q
}

func other(x int) int { return helper.Double(x) }

func shadow(local func(int) int) int { return local(1) }
