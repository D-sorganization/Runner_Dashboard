export const operationCount = (n?: number | null) =>
  n != null && Number.isSafeInteger(n) && n >= 0 ? n : undefined;
