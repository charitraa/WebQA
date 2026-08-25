import { useEffect, useState } from "react";
import { listAdminUsers } from "../api/client";
import type { User } from "../api/client";

// BUG-E: this page is routed without ProtectedRoute and the backend does not
// check the caller's role, so any visitor can read the full user list.
export default function Admin() {
  const [users, setUsers] = useState<User[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listAdminUsers()
      .then(setUsers)
      .catch(() => setError("Could not load users"));
  }, []);

  return (
    <section className="page">
      <h1>Admin</h1>
      <p className="muted">User administration</p>

      {error ? (
        <p className="error" role="alert">
          {error}
        </p>
      ) : (
        <table className="admin-table">
          <thead>
            <tr>
              <th>ID</th>
              <th>Name</th>
              <th>Email</th>
              <th>Role</th>
            </tr>
          </thead>
          <tbody>
            {users.map((user) => (
              <tr key={user.id} data-testid={`user-${user.id}`}>
                <td>{user.id}</td>
                <td>{user.name}</td>
                <td>{user.email}</td>
                <td>{user.role}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
