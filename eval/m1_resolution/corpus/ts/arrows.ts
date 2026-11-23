import { helper } from "./util";
export const a = (x: number) => helper(x);
export const b = (x: number) => helper(x) + 1;
const local = (x: number) => helper(x);
export function callsLocal(): number { return local(3); }