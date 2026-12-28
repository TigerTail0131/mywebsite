import fs from "node:fs";
import path from "node:path";

const INPUT_PATH = process.env.FARES_INPUT || "fares.json";
const OUTPUT_PATH = process.env.FARES_OUTPUT || "public/fares-index.json";
const REPORT_PATH = process.env.FARES_REPORT || "public/fares-report.json";

function parseOrRescueJson(raw) {
  try {
    return { data: JSON.parse(raw), rescued: false };
  } catch {
    const marker = '},\n  "';
    let idx = raw.lastIndexOf(marker);
    while (idx !== -1) {
      const candidate = `${raw.slice(0, idx + 1)}\n  }\n}\n`;
      try {
        return { data: JSON.parse(candidate), rescued: true };
      } catch {
        idx = raw.lastIndexOf(marker, idx - 1);
      }
    }
    throw new Error("Unable to parse or rescue fares.json");
  }
}

function normalizeCompany(company) {
  return String(company || "").trim().toUpperCase();
}

function normalizeRoute(route) {
  return String(route || "").trim().toUpperCase();
}

function buildIndex(rawData) {
  const busMap = rawData?.bus && typeof rawData.bus === "object" ? rawData.bus : {};
  const index = {};
  const anomalies = [];

  for (const [routeId, entry] of Object.entries(busMap)) {
    if (!entry || typeof entry !== "object") continue;

    const company = normalizeCompany(entry.company);
    const route = normalizeRoute(entry.route);
    if (!company || !route) {
      anomalies.push({ type: "missing_company_or_route", routeId });
      continue;
    }

    const sections = Array.isArray(entry.sections)
      ? entry.sections
          .map((s) => ({
            fromSeq: Number(s.fromSeq),
            toSeq: Number(s.toSeq),
            stopSeq: Number(s.stopSeq),
            fare: Number(s.fare),
          }))
          .filter((s) => Number.isFinite(s.fromSeq) && Number.isFinite(s.fare))
      : [];

    const maxSeq = sections.reduce(
      (max, s) => Math.max(max, s.toSeq || s.fromSeq || 0),
      0
    );

    const record = {
      routeId,
      company,
      route,
      fullFare: Number(entry.fullFare ?? 0),
      maxSeq,
      sections,
    };

    const key = `${company}:${route}`;
    if (!index[key]) index[key] = [];
    index[key].push(record);

    for (const s of sections) {
      if (s.fare === 0 || s.fare === 1.2) {
        anomalies.push({
          type: "sentinel_or_zero_fare",
          key,
          routeId,
          fromSeq: s.fromSeq,
          toSeq: s.toSeq,
          fare: s.fare,
        });
      }
    }
  }

  return {
    source: rawData?.source ?? "unknown",
    generatedAt: new Date().toISOString(),
    routes: index,
    anomalyCount: anomalies.length,
    anomalies,
  };
}

function main() {
  const raw = fs.readFileSync(INPUT_PATH, "utf8");
  const { data, rescued } = parseOrRescueJson(raw);
  const built = buildIndex(data);

  fs.mkdirSync(path.dirname(OUTPUT_PATH), { recursive: true });
  const tmpOutput = `${OUTPUT_PATH}.tmp`;
  fs.writeFileSync(tmpOutput, JSON.stringify(built), "utf8");
  fs.renameSync(tmpOutput, OUTPUT_PATH);

  fs.mkdirSync(path.dirname(REPORT_PATH), { recursive: true });
  fs.writeFileSync(REPORT_PATH, JSON.stringify(built.anomalies, null, 2), "utf8");

  console.log(
    JSON.stringify(
      {
        rescued,
        routeKeys: Object.keys(built.routes).length,
        anomalyCount: built.anomalyCount,
        output: OUTPUT_PATH,
      },
      null,
      2
    )
  );
}

main();
