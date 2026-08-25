import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { resetPassword } from "../api/client";

export default function ResetPassword() {
  const [params] = useSearchParams();
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    if (password !== confirm) {
      setError("Passwords do not match");
      return;
    }
    try {
      await resetPassword(params.get("token") || "", password);
      setDone(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not reset password");
    }
  };

  return (
    <section className="page">
      <h1>Reset password</h1>
      {done ? (
        <p className="success" role="status">
          Your password has been reset.
        </p>
      ) : (
        <form onSubmit={handleSubmit} className="form">
          <label htmlFor="newPassword">New password</label>
          <input
            id="newPassword"
            name="password"
            type="password"
            required
            minLength={8}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />

          <label htmlFor="confirmNewPassword">Confirm new password</label>
          <input
            id="confirmNewPassword"
            name="confirmPassword"
            type="password"
            required
            minLength={8}
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
          />

          {error && (
            <p className="error" role="alert">
              {error}
            </p>
          )}

          <button type="submit">Reset password</button>
        </form>
      )}
      <p className="links">
        <Link to="/login">Back to sign in</Link>
      </p>
    </section>
  );
}
