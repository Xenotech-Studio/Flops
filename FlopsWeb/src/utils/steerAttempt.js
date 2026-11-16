/** Drop temporary reasoning only; committed text, tools and injections survive. */
export function resetSteeredAttempt(blocks, stepStart = 0) {
  const start = Number.isInteger(stepStart) && stepStart >= 0 ? stepStart : blocks.length;
  return blocks.filter((block, index) => index < start || block?.type !== 'thinking');
}
