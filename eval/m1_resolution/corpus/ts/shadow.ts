import { helper } from "./util";
import lodash from "lodash";
import def0 from "./util";
export function shadow(helper: number) { return helper(1); }
export function usesLodash() { return lodash(); }
export function attr(o: any) { return o.method(); }
export function twin() { return 1; }
export function twin() { return 2; }
export function caller() { return twin(); }
export function made() { return new Calc(); }
export function usesDefault() { return def0(); }