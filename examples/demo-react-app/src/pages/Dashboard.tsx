import { useEffect, useState } from "react";
import { getStats } from "../api/client";
import type { Stats } from "../api/client";
import { useAuth } from "../auth/AuthContext";

export default function Dashboard() {
  const { user } = useAuth();
  const [stats, setStats] = useState<Stats | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let active = true;
    // BUG-H: /api/stats deliberately takes about six seconds, so the loading
    // state stays on screen far longer than a user would tolerate.
    getStats()
      .then((result) => {
        if (active) {
          setStats(result);
        }
      })
      .catch(() => {
        if (active) {
          setStats(null);
        }
      })
      .finally(() => {
        if (active) {
          setLoading(false);
        }
      });
    return () => {
      active = false;
    };
  }, []);

  // BUG-G: `user.preferences` is never populated by the API, so reading
  // `.theme` from it throws a TypeError that surfaces in the console.
  const preferences = (user as unknown as { preferences?: { theme: string } })?.preferences;
  const theme = (preferences as { theme: string }).theme;

  return (
    <section className="page">
      <h1>Dashboard</h1>
      <p>Welcome back, {user?.name}.</p>
      <p className="muted">Theme: {theme}</p>

      {loading ? (
        <p className="loading" role="status">
          Loading your statistics...
        </p>
      ) : stats ? (
        <ul className="stats">
          <li data-testid="stat-posts">Posts: {stats.posts}</li>
          <li data-testid="stat-users">Users: {stats.users}</li>
          <li data-testid="stat-visits">Visits today: {stats.visitsToday}</li>
        </ul>
      ) : (
        <p className="error" role="alert">
          Statistics are unavailable.
        </p>
      )}
    </section>
  );
}
