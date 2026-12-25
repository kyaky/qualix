import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  apiV1,
  type GraphEdge,
  type GraphNode,
  type HierarchyGraph,
  type HierarchyNode,
  type NetworkGraph,
} from "./api";
import { useI18n } from "./i18n";

interface Props {
  busy: boolean;
  privacyRevision: number;
  knownPrivacyRevision: number;
  privacyEpoch: number;
  refreshKey: number;
  onPrivacyAdopted?: (revision: number) => void;
}

type Mode = "relationships" | "cooccurrence" | "hierarchy";

interface PositionedNode extends GraphNode {
  x: number;
  y: number;
  r: number;
}

const TYPE_COLORS: Record<string, string> = {
  case: "#d9822b",
  source: "#3b82c4",
  memo: "#8c6bb1",
  code: "#2f9e6e",
  relationship: "#b44fa0",
  folder: "#7a7a7a",
};

function nodeColor(type: string): string {
  return TYPE_COLORS[type] || "#6b7280";
}

function networkLayout(data: NetworkGraph): {
  nodes: PositionedNode[];
  edges: Array<{ edge: GraphEdge; x1: number; y1: number; x2: number; y2: number }>;
} {
  const n = data.nodes.length;
  const maxDeg = Math.max(1, ...data.nodes.map((d) => d.degree || 1));
  const cx = 260;
  const cy = 220;
  const radius = n <= 2 ? 110 : 160;
  const positioned: PositionedNode[] = data.nodes.map((node, idx) => {
    const angle = n === 1 ? 0 : (2 * Math.PI * idx) / n - Math.PI / 2;
    return {
      ...node,
      x: n === 1 ? cx : cx + radius * Math.cos(angle),
      y: n === 1 ? cy : cy + radius * Math.sin(angle),
      r: 9 + 9 * ((node.degree || 0) / maxDeg),
    };
  });
  const byId = new Map(positioned.map((node) => [node.id, node]));
  const edges = data.edges.flatMap((edge) => {
    const a = byId.get(edge.source);
    const b = byId.get(edge.target);
    if (!a || !b) return [];
    return [{ edge, x1: a.x, y1: a.y, x2: b.x, y2: b.y }];
  });
  return { nodes: positioned, edges };
}

function buildNetworkSvg(data: NetworkGraph, title: string): string {
  const { nodes, edges } = networkLayout(data);
  const esc = (value: string) =>
    String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const lines = edges.map(({ edge, x1, y1, x2, y2 }) => {
    const width = edge.weight ? Math.min(6, 1 + Math.log2(edge.weight)) : 1.2;
    return `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="#9ca3af" stroke-width="${width.toFixed(1)}" />`;
  }).join("\n");
  const dots = nodes.map((node) =>
    `<g><circle cx="${node.x.toFixed(1)}" cy="${node.y.toFixed(1)}" r="${node.r.toFixed(1)}" fill="${nodeColor(node.type)}" stroke="#fff" stroke-width="1.5" />` +
    `<text x="${node.x.toFixed(1)}" y="${(node.y + node.r + 13).toFixed(1)}" text-anchor="middle" font-size="11" fill="#1f2937">${esc(node.label.slice(0, 22))}</text></g>`,
  ).join("\n");
  return `<svg xmlns="http://www.w3.org/2000/svg" width="520" height="460" viewBox="0 0 520 460" role="img" aria-label="${esc(title)}">` +
    `<rect width="520" height="460" fill="#ffffff" />` +
    `<text x="16" y="24" font-size="14" font-weight="600" fill="#111827">${esc(title)}</text>` +
    `<g>${lines}</g><g>${dots}</g></svg>`;
}

function flattenHierarchy(roots: HierarchyNode[], depth = 0): Array<{
  id: string; name: string; references: number; sources: number; depth: number;
}> {
  const out: Array<{ id: string; name: string; references: number; sources: number; depth: number }> = [];
  roots.forEach((node) => {
    out.push({ id: node.id, name: node.name, references: node.references, sources: node.sources, depth });
    out.push(...flattenHierarchy(node.children || [], depth + 1));
  });
  return out;
}

function HierarchyTree({ roots }: { roots: HierarchyNode[] }) {
  const { t } = useI18n();
  if (roots.length === 0) {
    return <p className="muted small">{t("explore.tree.empty")}</p>;
  }
  return (
    <ul className="explore-tree">
      {roots.map((node) => (
        <li key={node.id}>
          <div className="explore-tree-node">
            <span className="explore-tree-dot" style={{ background: nodeColor("code") }} />
            <strong>{node.name}</strong>
            <span className="muted small">
              {t("explore.tree.counts", { references: node.references, sources: node.sources })}
            </span>
          </div>
          {node.children && node.children.length > 0 && (
            <HierarchyTree roots={node.children} />
          )}
        </li>
      ))}
    </ul>
  );
}

export default function ExplorePanel({
  busy, privacyRevision, knownPrivacyRevision, privacyEpoch,
  refreshKey, onPrivacyAdopted,
}: Props) {
  const { t } = useI18n();
  const [mode, setMode] = useState<Mode>("relationships");
  const [data, setData] = useState<NetworkGraph | HierarchyGraph | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const effectivePrivacyRef = useRef(Math.max(privacyRevision, knownPrivacyRevision));
  const onPrivacyAdoptedRef = useRef(onPrivacyAdopted);
  onPrivacyAdoptedRef.current = onPrivacyAdopted;
  const prevKnownRef = useRef(knownPrivacyRevision);
  const prevEpochRef = useRef(privacyEpoch);
  const mountedRef = useRef(true);
  const seqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      seqRef.current += 1;
    };
  }, []);

  const load = useCallback(async () => {
    const seq = ++seqRef.current;
    const privacyAtStart = effectivePrivacyRef.current;
    setLoading(true);
    setError(null);
    try {
      const res = await apiV1.graph(mode);
      const rev = res.privacy_revision;
      const current = mountedRef.current && seq === seqRef.current;
      if (typeof rev === "number") {
        if (rev < effectivePrivacyRef.current) return;
        if (rev > effectivePrivacyRef.current) {
          effectivePrivacyRef.current = rev;
          onPrivacyAdoptedRef.current?.(rev);
          if (mountedRef.current) {
            setData(null);
            if (current) setData(res);
            else setReloadTick((v) => v + 1);
          }
          return;
        }
      } else if (!current || effectivePrivacyRef.current !== privacyAtStart) {
        // Fail closed for malformed/older responses lacking a revision.
        return;
      }
      if (!current || effectivePrivacyRef.current !== privacyAtStart) return;
      setData(res);
    } catch (e) {
      if (mountedRef.current && seq === seqRef.current) {
        setData(null);
        setError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (mountedRef.current && seq === seqRef.current) setLoading(false);
    }
  }, [mode]);

  useEffect(() => {
    void load();
  }, [load, refreshKey, reloadTick]);

  useEffect(() => {
    const epochChanged = prevEpochRef.current !== privacyEpoch;
    const knownChanged = prevKnownRef.current !== knownPrivacyRevision;
    prevEpochRef.current = privacyEpoch;
    prevKnownRef.current = knownPrivacyRevision;
    if (epochChanged || (knownChanged
        && knownPrivacyRevision > effectivePrivacyRef.current)) {
      if (knownPrivacyRevision > effectivePrivacyRef.current) {
        effectivePrivacyRef.current = knownPrivacyRevision;
      }
      seqRef.current += 1;
      setData(null);
      void load();
    }
  }, [privacyRevision, knownPrivacyRevision, privacyEpoch, load]);

  const network = mode !== "hierarchy" ? (data as NetworkGraph | null) : null;
  const hierarchy = mode === "hierarchy" ? (data as HierarchyGraph | null) : null;
  const layout = useMemo(() => (network ? networkLayout(network) : null), [network]);
  const flatHierarchy = useMemo(
    () => (hierarchy ? flattenHierarchy(hierarchy.roots || []) : []),
    [hierarchy],
  );

  const download = (filename: string, content: string, mime: string) => {
    const blob = new Blob([content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const exportSvg = () => {
    if (!network) return;
    const title = mode === "cooccurrence"
      ? t("explore.svgTitle.cooccurrence")
      : t("explore.exportTitle.relationships");
    download(`qualix-explore-${mode}.svg`, buildNetworkSvg(network, title), "image/svg+xml");
  };

  const exportJson = () => {
    if (!data) return;
    download(`qualix-explore-${mode}.json`, JSON.stringify(data, null, 2), "application/json");
  };

  const modes: Array<[Mode, string]> = [
    ["relationships", t("explore.mode.relationships")],
    ["cooccurrence", t("explore.mode.cooccurrence")],
    ["hierarchy", t("explore.mode.hierarchy")],
  ];

  return (
    <div className="page explore-page">
      <div className="page-head">
        <div>
          <h2>{t("explore.heading")}</h2>
          <p className="muted">
            {t("explore.intro")}
          </p>
        </div>
        <div className="page-actions">
          <button className="btn subtle" disabled={busy || !network} onClick={exportSvg}>
            {t("explore.downloadSvg")}
          </button>
          <button className="btn subtle" disabled={busy || !data} onClick={exportJson}>
            {t("explore.downloadJson")}
          </button>
        </div>
      </div>

      <div className="card explore-builder">
        <div className="compare-modes" role="tablist" aria-label={t("explore.typeAria")}>
          {modes.map(([value, label]) => (
            <button key={value} role="tab" aria-selected={mode === value}
              className={`btn ${mode === value ? "primary" : "subtle"} compact`}
              disabled={busy}
              onClick={() => {
                if (value === mode) return;
                seqRef.current += 1;
                setMode(value);
                setData(null);
                setError(null);
              }}>
              {label}
            </button>
          ))}
        </div>
        <p className="muted small explore-caption">
          {mode === "relationships"
            ? t("explore.caption.relationships")
            : mode === "cooccurrence"
              ? t("explore.caption.cooccurrence")
              : t("explore.caption.hierarchy")}
        </p>
      </div>

      {error && (
        <div className="warning-box" role="alert">
          <strong>{t("explore.loadError", { error })}</strong>
          <div>
            <button className="btn subtle compact" disabled={busy}
              onClick={() => void load()}>{t("explore.retry")}</button>
          </div>
        </div>
      )}

      {loading && !data ? (
        <p className="muted">{t("explore.loading")}</p>
      ) : !data ? (
        <p className="muted">{t("explore.noData")}</p>
      ) : mode === "hierarchy" ? (
        <div className="card">
          <div className="card-head">
            <div>
              <h3>{t("explore.hierarchyTitle")}</h3>
              <p className="muted small">{t("explore.codeCount", { count: flatHierarchy.length })}</p>
            </div>
          </div>
          {flatHierarchy.length === 0 ? (
            <p className="muted small">{t("explore.noCodes")}</p>
          ) : (
            <>
              <HierarchyTree roots={hierarchy?.roots || []} />
              <div className="explore-table-wrap">
                <table className="compare-table" aria-label={t("explore.hierarchyTableAria")}>
                  <thead>
                    <tr>
                      <th scope="col">{t("explore.col.code")}</th>
                      <th scope="col">{t("explore.col.depth")}</th>
                      <th scope="col">{t("explore.col.references")}</th>
                      <th scope="col">{t("explore.col.sources")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {flatHierarchy.map((row) => (
                      <tr key={row.id}>
                        <th scope="row">{row.name}</th>
                        <td>{row.depth}</td>
                        <td>{row.references}</td>
                        <td>{row.sources}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </div>
      ) : network && network.nodes.length === 0 ? (
        <div className="card">
          <p className="muted">
            {mode === "cooccurrence"
              ? t("explore.empty.cooccurrence")
              : t("explore.empty.relationships")}
          </p>
        </div>
      ) : network && layout ? (
        <>
          <div className="card">
            <div className="card-head">
              <div>
                <h3>{mode === "cooccurrence" ? t("explore.networkTitle.cooccurrence") : t("explore.networkTitle.relationships")}</h3>
                <p className="muted small">
                  {t("explore.graphStats", { nodes: network.nodes.length, edges: network.edges.length })}
                </p>
              </div>
            </div>
            <div className="explore-svg-wrap">
              <svg viewBox="0 0 520 460" className="explore-svg" role="img"
                aria-label={mode === "cooccurrence" ? t("explore.svgTitle.cooccurrence") : t("explore.svgTitle.relationships")}>
                <g>
                  {layout.edges.map(({ edge, x1, y1, x2, y2 }, idx) => (
                    <line key={`${edge.source}-${edge.target}-${idx}`}
                      x1={x1} y1={y1} x2={x2} y2={y2}
                      stroke="#9ca3af"
                      strokeWidth={edge.weight ? Math.min(6, 1 + Math.log2(edge.weight)) : 1.2} />
                  ))}
                </g>
                <g>
                  {layout.nodes.map((node) => (
                    <g key={node.id}>
                      <circle cx={node.x} cy={node.y} r={node.r}
                        fill={nodeColor(node.type)} stroke="#fff" strokeWidth={1.5}>
                        <title>{t("explore.nodeTitle", { label: node.label, type: node.type, degree: node.degree })}</title>
                      </circle>
                      <text x={node.x} y={node.y + node.r + 13} textAnchor="middle"
                        fontSize={11} fill="#1f2937">
                        {node.label.length > 22 ? `${node.label.slice(0, 21)}…` : node.label}
                      </text>
                    </g>
                  ))}
                </g>
              </svg>
            </div>
          </div>
          <div className="explore-tables">
            <div className="card">
              <h3>{t("explore.nodesHeading", { count: network.nodes.length })}</h3>
              <div className="explore-table-wrap">
                <table className="compare-table" aria-label={t("explore.nodesTableAria")}>
                  <thead>
                    <tr>
                      <th scope="col">{t("explore.col.label")}</th>
                      <th scope="col">{t("explore.col.type")}</th>
                      <th scope="col">{t("explore.col.degree")}</th>
                      {mode === "cooccurrence" && <th scope="col">{t("explore.col.references")}</th>}
                      <th scope="col">{t("explore.col.betweenness")}</th>
                      <th scope="col">{t("explore.col.closeness")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {network.nodes.map((node) => (
                      <tr key={node.id}>
                        <th scope="row" title={node.path}>{node.label}</th>
                        <td>{node.type}</td>
                        <td>{node.degree}</td>
                        {mode === "cooccurrence" && <td>{node.references ?? 0}</td>}
                        <td>{node.betweenness.toFixed(3)}</td>
                        <td>{node.closeness.toFixed(3)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
            <div className="card">
              <h3>{t("explore.edgesHeading", { count: network.edges.length })}</h3>
              {network.edges.length === 0 ? (
                <p className="muted small">{t("explore.noEdges")}</p>
              ) : (
                <div className="explore-table-wrap">
                  <table className="compare-table" aria-label={t("explore.edgesTableAria")}>
                    <thead>
                      <tr>
                        <th scope="col">{t("explore.col.source")}</th>
                        <th scope="col">{t("explore.col.target")}</th>
                        {mode === "cooccurrence" ? <th scope="col">{t("explore.col.sharedSources")}</th>
                          : <th scope="col">{t("explore.col.name")}</th>}
                      </tr>
                    </thead>
                    <tbody>
                      {network.edges.map((edge, idx) => {
                        const label = (id: string) =>
                          network.nodes.find((n) => n.id === id)?.label || id.slice(0, 8);
                        return (
                          <tr key={`${edge.source}-${edge.target}-${idx}`}>
                            <th scope="row">{label(edge.source)}</th>
                            <td>{label(edge.target)}</td>
                            {mode === "cooccurrence"
                              ? <td>{edge.weight ?? 0}</td>
                              : <td>{edge.name || "—"}</td>}
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </div>
        </>
      ) : null}
    </div>
  );
}
