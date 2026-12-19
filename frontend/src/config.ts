// Backend address, shared by every view so they all use the same default
export const API_URL = (
   import.meta.env.VITE_API_BASE_URL || "http://localhost:8000"
).replace(/\/$/, "");
