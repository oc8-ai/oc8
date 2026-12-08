import { describe, expect, it } from "vitest";
import { buttonVariants } from "./button";

describe("buttonVariants", () => {
  it("presses with a scale that transitions, and keeps the colour transitions", () => {
    const cls = buttonVariants();
    expect(cls).toContain("active:scale-[0.97]");
    const transition = cls.split(" ").find((c) => c.startsWith("transition-["))!;
    for (const prop of ["color", "background-color", "border-color", "fill", "stroke", "scale"]) {
      expect(transition).toContain(prop);
    }
  });
});
