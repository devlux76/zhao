package main

type Counter struct{ n int }

func (c *Counter) Inc(y int) int { return c.n + y }

func useMethod(c *Counter) int { return c.Inc(1) }
