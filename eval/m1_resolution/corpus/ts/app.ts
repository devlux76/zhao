import { helper, double } from "./util";
export function main(): number { return helper(1); }
export const run = (x: number) => double(x);
export function chain(): number { return main(); }
export function viaArrow(): number { return run(2); }