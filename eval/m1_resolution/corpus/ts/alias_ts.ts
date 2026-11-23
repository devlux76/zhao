import { helper as h } from "./util";
export function useH(): number { return h(1); }
export function useOrig(): number { return helper(2); }