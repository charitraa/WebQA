import { useState } from "react";
import { Link } from "react-router-dom";
import { requestPasswordReset } from "../api/client";

export default function ForgotPassword() {
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      // BUG-B lives in requestPasswordReset: it posts `{ userEmail }` while
      // the backend reads `email`, so this request fails with HTTP 500.
      await requestPasswordReset(email);
      setSent(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not send reset link");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="page">
      <h1>Forgot password</h1>
      {sent ? (
        <p className="success" role="status">
          Check your inbox for a reset link.
        </p>
      ) : (
        <form onSubmit={handleSubmit} className="form">
          <label htmlFor="email">Email</label>
          <input
            id="email"
            name="email"
            type="email"
            required
            placeholder="you@example.com"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />

          {error && (
            <p className="error" role="alert">
              {error}
            </p>
          )}

          <button type="submit" disabled={submitting}>
            Send reset link
          </button>
        </form>
      )}
      <p className="links">
        <Link to="/login">Back to sign in</Link>
      </p>
    </section>
  );
}
