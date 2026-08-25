import type { Post } from "../api/client";

interface PostCardProps {
  post: Post;
  onDelete: (id: number) => void;
  busy: boolean;
}

export default function PostCard({ post, onDelete, busy }: PostCardProps) {
  return (
    <article className="post-card" data-testid={`post-${post.id}`}>
      <h3>{post.title}</h3>
      <p>{post.body}</p>
      <button
        type="button"
        className="danger"
        disabled={busy}
        onClick={() => onDelete(post.id)}
      >
        Delete
      </button>
    </article>
  );
}
