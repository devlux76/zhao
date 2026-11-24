package sub

func base(x int) int { return x + 1 }

type S struct{}

func (s *S) Wrap(x int) int { return base(x) }
