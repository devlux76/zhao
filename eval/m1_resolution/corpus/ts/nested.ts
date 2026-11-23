export function base(x: number): number { return x; }
export function outer(x: number): number {
    function midA(y: number) { return base(y); }
    function midB(y: number) { return midA(y); }
    function deep(z: number) { return base(z); }
    return midB(x);
}