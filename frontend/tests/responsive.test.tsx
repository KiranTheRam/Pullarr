import { afterEach, expect, test } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import DataTable from "../src/components/DataTable";

afterEach(cleanup);

test("mobile labels follow conditional columns without losing selection or actions", async () => {
  const user = userEvent.setup();
  const { container, rerender } = render(<DataTable><thead><tr>{false && <th>Select</th>}<th>Title</th><th><span>Status</span></th><th /></tr></thead><tbody>{[1, 2].map((id) => <tr key={id}><td>Comic {id}</td><td>Missing</td><td><button>Search {id}</button></td></tr>)}</tbody></DataTable>);
  expect(Array.from(container.querySelectorAll("tbody td"), (el) => el.getAttribute("data-label"))).toEqual(["Title", "Status", "", "Title", "Status", ""]);
  expect(screen.getAllByRole("button")).toHaveLength(2);
  rerender(<DataTable><thead><tr><th><input type="checkbox" aria-label="Select all" /></th><th>Title</th></tr></thead><tbody><tr><td><input type="checkbox" aria-label="Select comic" /></td><td>Comic</td></tr></tbody></DataTable>);
  expect(container.querySelector("tbody td:last-child")?.getAttribute("data-label")).toBe("Title");
  await user.click(screen.getByRole("checkbox", { name: "Select all" }));
  expect((screen.getByRole("checkbox", { name: "Select all" }) as HTMLInputElement).checked).toBe(true);
});
