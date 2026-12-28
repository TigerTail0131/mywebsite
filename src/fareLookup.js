export function makeRouteKey(company, route) {
  return `${String(company || "").trim().toUpperCase()}:${String(route || "")
    .trim()
    .toUpperCase()}`;
}

export function createFareLookup(faresIndexData) {
  const routesMap = faresIndexData?.routes || {};

  function getCandidates(company, route) {
    return routesMap[makeRouteKey(company, route)] || [];
  }

  function pickEntry(company, route, { stopCount = null, boardingSeq = null } = {}) {
    const candidates = getCandidates(company, route);
    if (candidates.length === 0) return null;
    if (candidates.length === 1) return candidates[0];

    let best = candidates[0];
    let bestScore = -Infinity;

    for (const entry of candidates) {
      let score = 0;

      if (boardingSeq != null && entry.sections.length > 0) {
        const coversBoarding = entry.sections.some(
          (s) => boardingSeq >= s.fromSeq && boardingSeq <= (s.toSeq || entry.maxSeq)
        );
        if (coversBoarding) score += 100;
      }

      if (stopCount != null && entry.maxSeq > 0) {
        score -= Math.abs(entry.maxSeq - stopCount);
      }

      if (score > bestScore) {
        bestScore = score;
        best = entry;
      }
    }

    return best;
  }

  function getFare(company, route, { boardingSeq = 1, alightingSeq = null, stopCount = null } = {}) {
    const entry = pickEntry(company, route, { stopCount, boardingSeq });
    if (!entry) return null;

    const matchingSections = entry.sections.filter((s) => {
      const endSeq = Number.isFinite(s.toSeq) && s.toSeq > 0 ? s.toSeq : entry.maxSeq;
      return boardingSeq >= s.fromSeq && boardingSeq <= endSeq;
    });

    if (matchingSections.length === 0) {
      return {
        fare: entry.fullFare,
        isFallbackFullFare: true,
        routeId: entry.routeId,
        company: entry.company,
        route: entry.route,
      };
    }

    // Pick the latest matching section start <= boardingSeq (handles sectional fare steps)
    matchingSections.sort((a, b) => a.fromSeq - b.fromSeq);
    const chosen = matchingSections[matchingSections.length - 1];

    return {
      fare: chosen.fare,
      isFallbackFullFare: false,
      fromSeq: chosen.fromSeq,
      toSeq: chosen.toSeq,
      routeId: entry.routeId,
      company: entry.company,
      route: entry.route,
      alightingSeq,
    };
  }

  return { getCandidates, pickEntry, getFare };
}
