import { Children, cloneElement, isValidElement, type ReactElement, type ReactNode, type TableHTMLAttributes } from "react";

type ChildProps = { children?: ReactNode; colSpan?: number; "data-label"?: string };

function labelText(node: ReactNode): string {
  return Children.toArray(node).map((child) => {
    if (typeof child === "string" || typeof child === "number") return String(child);
    return isValidElement<ChildProps>(child) ? labelText(child.props.children) : "";
  }).join("").trim();
}

/** Keep desktop columns, with labelled, wrapping rows on phones. */
export default function DataTable({ children, className = "", ...props }: TableHTMLAttributes<HTMLTableElement>) {
  const sections = Children.toArray(children);
  const head = sections.find((child) => isValidElement(child) && child.type === "thead") as ReactElement<ChildProps> | undefined;
  const headerRow = Children.toArray(head?.props.children).find((child) => isValidElement(child) && child.type === "tr") as ReactElement<ChildProps> | undefined;
  const labels = Children.toArray(headerRow?.props.children).map((child) => isValidElement<ChildProps>(child) ? labelText(child.props.children) : "");

  return <div className="table-region">
    <table {...props} role="table" className={`data-table ${className}`.trim()}>
      {Children.map(children, (section) => {
        if (!isValidElement<ChildProps>(section) || section.type !== "tbody") return section;
        return cloneElement(section, { children: Children.map(section.props.children, (row) => {
          if (!isValidElement<ChildProps>(row) || row.type !== "tr") return row;
          let column = 0;
          return cloneElement(row, { children: Children.map(row.props.children, (cell) => {
            if (!isValidElement<ChildProps>(cell) || cell.type !== "td") return cell;
            const label = labels[column] || "";
            column += cell.props.colSpan ?? 1;
            return cloneElement(cell, { "data-label": cell.props["data-label"] ?? label });
          }) });
        }) });
      })}
    </table>
  </div>;
}
