export const PAGE_SIZE = 50;

export function PageControls({ offset, next, pending, setOffset }: {
  offset: number; next: boolean; pending: boolean; setOffset: (offset: number) => void;
}) {
  return <div className="table-actions" style={{ display: "flex", gap: 12, marginBlock: 12 }}>
    <button className="btn" disabled={offset === 0 || pending} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>Previous</button>
    <span>Page {Math.floor(offset / PAGE_SIZE) + 1}</span>
    <button className="btn" disabled={!next || pending} onClick={() => setOffset(offset + PAGE_SIZE)}>Next</button>
  </div>;
}
