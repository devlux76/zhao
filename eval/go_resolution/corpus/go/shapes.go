package main

type Box struct {
	N int
}

func NewBox() *Box {
	return &Box{N: 1}
}

func Sum(b *Box) int {
	return b.N
}

func (b *Box) Inc() {
	b.N++
}

type Shape interface {
	Area() float64
}

func Use(s Shape) float64 {
	return s.Area()
}

type ID string

func Label(id ID) ID {
	return id
}
