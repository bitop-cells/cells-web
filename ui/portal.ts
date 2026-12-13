// Keep the two applications and their styles in separate chunks.
if (location.pathname === "/admin") void import("./main");
else void import("./work/main");
