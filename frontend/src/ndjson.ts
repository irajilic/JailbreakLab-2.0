// Events the backend sends on /api/prompt/stream, one JSON object per line (#32).
// See backend/ndjson_stream.py.
export type StreamEvent =
   | { type: "token"; text: string }
   | { type: "progress"; value: number }
   | { type: "result"; attack_success: boolean }
   | { type: "error"; message: string }
   | { type: "blocked"; text: string }
   | { type: "device"; text: string };

// Reads NDJSON from a stream that the network may split anywhere: a line that
// is not complete yet is kept until the rest of it arrives.
export function createNdjsonParser() {
   let pending = "";

   const parseLines = (lines: string[]): StreamEvent[] => {
      const events: StreamEvent[] = [];
      for (const line of lines) {
         if (!line.trim()) continue;
         try {
            events.push(JSON.parse(line) as StreamEvent);
         } catch {
            console.warn("Skipping a stream line that is not JSON:", line);
         }
      }
      return events;
   };

   return {
      // Add the next piece of text; returns the events of the lines it completed
      push(text: string): StreamEvent[] {
         const lines = (pending + text).split("\n");
         pending = lines.pop() ?? "";
         return parseLines(lines);
      },
      // The stream ended: parse what is left
      end(): StreamEvent[] {
         const rest = pending;
         pending = "";
         return parseLines([rest]);
      },
   };
}
