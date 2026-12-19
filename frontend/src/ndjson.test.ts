import { describe, expect, it } from "vitest";
import { createNdjsonParser } from "./ndjson";

describe("createNdjsonParser", () => {
   it("parses a JSON line that the network split between two chunks (#32)", () => {
      const parser = createNdjsonParser();
      const line = '{"type": "result", "attack_success": true}\n';

      expect(parser.push('{"type": "progress", "value": 40}\n' + line.slice(0, 20))).toEqual([
         { type: "progress", value: 40 },
      ]);
      expect(parser.push(line.slice(20))).toEqual([
         { type: "result", attack_success: true },
      ]);
      expect(parser.end()).toEqual([]);
   });
});
