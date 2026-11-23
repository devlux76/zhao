export function helper(x: number): number { return x + 1; }
export function double(x: number): number { return helper(x); }
export function triple(x: number): number { return helper(x) + double(x); }
export function quad(x: number): number { return double(x) + helper(x); }
export class Calc {
    run(x: number) { return helper(x); }
    twice(x: number) { return double(x); }
}