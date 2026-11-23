export interface Shape { area(): number; }
export type Id = string;
export function compute(x: number): number { return x; }
export class Impl {
    area() { return compute(); }
    side() { return compute(); }
}