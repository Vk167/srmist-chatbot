import os
import json
import hashlib
import logging
from typing import List, Dict, Optional, Tuple
from datetime import datetime
import gc

from langchain.docstore.document import Document
from pymongo import MongoClient
from urllib.parse import quote_plus

from langchain_huggingface import HuggingFaceEmbeddings
from langchain_community.vectorstores import FAISS

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

from configfile import CONFIG

embedding_config = CONFIG['embedding']
mongodb = CONFIG['mongodb']


class UnifiedFAISSEmbeddingsManager:
    """Unified FAISS embeddings for both PDF and URL content"""

    def __init__(self, mongo_config: Dict, embedding_config: Dict, output_dir: str, batch_size: int = 100):
        self.mongo_config = mongo_config
        self.embedding_config = embedding_config
        self.output_dir = output_dir
        self.batch_size = batch_size
        self.embeddings_model = None
        self.mongo_client = None

        # Validate and initialize
        self._validate_config()
        self._init_mongo_connection()
        self._init_embeddings_model()

    def _validate_config(self):
        """Validate configuration parameters"""
        required_mongo_keys = ['host', 'port', 'database']
        for key in required_mongo_keys:
            if key not in self.mongo_config:
                raise ValueError(f"Missing required MongoDB config: {key}")

        required_embedding_keys = ['model_name']
        for key in required_embedding_keys:
            if key not in self.embedding_config:
                raise ValueError(f"Missing required embedding config: {key}")

    def _init_mongo_connection(self):
        """Initialize MongoDB connection with authentication"""
        try:
            username = self.mongo_config.get('username')
            password = self.mongo_config.get('password')
            host = self.mongo_config['host']
            port = self.mongo_config.get('port', 10255)
            database = self.mongo_config['database']

            ssl = self.mongo_config.get('ssl', False)
            replica_set = self.mongo_config.get('replicaSet')
            retry_writes = self.mongo_config.get('retrywrites', True)
            max_idle_time = self.mongo_config.get('maxIdleTimeMS', 120000)

            if username and password:
                username_encoded = quote_plus(username)
                password_encoded = quote_plus(password)
                connection_string = f"mongodb://{username_encoded}:{password_encoded}@{host}:{port}/{database}"
            else:
                connection_string = f"mongodb://{host}:{port}/{database}"

            connection_params = {
                "ssl": ssl,
                "retryWrites": retry_writes,
                "maxIdleTimeMS": max_idle_time,
                "tlsAllowInvalidCertificates": True,
                "serverSelectionTimeoutMS": 5000
            }

            if replica_set:
                connection_params["replicaSet"] = replica_set

            self.mongo_client = MongoClient(connection_string, **connection_params)
            self.mongo_client.server_info()
            logger.info(f"MongoDB connected: {host}/{database}")

        except Exception as e:
            logger.error(f"Failed to connect to MongoDB: {e}")
            raise

    def _init_embeddings_model(self):
        """Initialize embeddings model"""
        try:
            logger.info(f"Loading embedding model: {self.embedding_config['model_name']}")
            self.embeddings_model = HuggingFaceEmbeddings(
                model_name=self.embedding_config["model_name"],
                model_kwargs={"device": self.embedding_config.get("device", "cpu")},
                encode_kwargs={"normalize_embeddings": self.embedding_config.get("normalize_embeddings", True)}
            )
            logger.info("Embedding model loaded successfully")
        except Exception as e:
            logger.error(f"Failed to load embedding model: {e}")
            raise

    def _calculate_content_hash(self, content: str, metadata: Dict) -> str:
        """Calculate hash for content and metadata"""

        def default_serializer(obj):
            if isinstance(obj, datetime):
                return obj.isoformat()
            return str(obj)

        metadata_str = json.dumps(metadata, sort_keys=True, ensure_ascii=False, default=default_serializer)
        combined = f"{content}|{metadata_str}"
        return hashlib.sha256(combined.encode('utf-8')).hexdigest()

    def load_url_chunks(self, limit: Optional[int] = None) -> List[Dict]:
        """Load URL/HTML chunks from MongoDB"""
        try:
            db = self.mongo_client[self.mongo_config['database']]
            collection = db.processed_chunks  # Your URL chunks collection

            # Optional filters
            query_filter = {}
            min_words = self.embedding_config.get("min_word_count", 5)
            query_filter["word_count"] = {"$gte": min_words}

            query = collection.find(query_filter).sort('created_at', -1)
            if limit:
                query = query.limit(limit)

            chunks = list(query)
            logger.info(f"Loaded {len(chunks)} URL chunks from MongoDB")

            # Convert ObjectIds to strings
            for chunk in chunks:
                if '_id' in chunk:
                    chunk['_id'] = str(chunk['_id'])

            return chunks

        except Exception as e:
            logger.error(f"Error loading URL chunks: {e}")
            return []

    def load_pdf_chunks(self, limit: Optional[int] = None) -> List[Dict]:
        """Load PDF chunks from MongoDB"""
        try:
            db = self.mongo_client[self.mongo_config['database']]

            # Adjust collection name based on your PDF setup
            # Common names: pdf_chunks, pdf_processed_chunks, document_chunks
            collection = db.processed_pdf_chunks  # ← Change this to match your PDF collection name

            query_filter = {}
            query = collection.find(query_filter).sort('created_at', -1)
            if limit:
                query = query.limit(limit)

            chunks = list(query)
            logger.info(f"Loaded {len(chunks)} PDF chunks from MongoDB")

            # Convert ObjectIds
            for chunk in chunks:
                if '_id' in chunk:
                    chunk['_id'] = str(chunk['_id'])

            return chunks

        except Exception as e:
            logger.error(f"Error loading PDF chunks: {e}")
            return []

    def create_documents_from_url_chunks(self, chunks: List[Dict]) -> List[Document]:
        """Convert URL chunks to LangChain Documents"""
        documents = []

        for chunk in chunks:
            try:
                required_fields = ['chunk_id', 'content', 'source_url', 'title', 'chunk_type']
                if not all(field in chunk for field in required_fields):
                    logger.warning(f"URL chunk missing required fields, skipping")
                    continue

                metadata = {
                    "chunk_id": chunk["chunk_id"],
                    "source": chunk["source_url"],
                    "url": chunk["source_url"],
                    "title": chunk["title"],
                    "chunk_type": chunk["chunk_type"],
                    "content_type": "url",  # ← KEY: Identifies as URL content
                    "source_type": "website",
                    "word_count": chunk.get("word_count", 0),
                    "processed_at": chunk.get("processed_at", ""),
                }

                # Add chunk-specific metadata
                if "metadata" in chunk and isinstance(chunk["metadata"], dict):
                    for key, value in chunk["metadata"].items():
                        if key not in metadata:  # Don't override
                            metadata[key] = value

                doc = Document(
                    page_content=chunk["content"],
                    metadata=metadata
                )
                documents.append(doc)

            except Exception as e:
                logger.warning(f"Error processing URL chunk: {e}")
                continue

        logger.info(f"Created {len(documents)} documents from URL chunks")
        return documents

    def create_documents_from_pdf_chunks(self, chunks: List[Dict]) -> List[Document]:
        """Convert PDF chunks to LangChain Documents"""
        documents = []

        for chunk in chunks:
            try:
                # Adjust field names based on your PDF chunk structure
                content = chunk.get("content") or chunk.get("text", "")
                if not content:
                    continue

                metadata = {
                    "chunk_id": chunk.get("chunk_id", f"pdf_{chunk.get('_id')}"),
                    "source": chunk.get("file_name") or chunk.get("filename", "unknown.pdf"),
                    "title": chunk.get("title") or chunk.get("file_name", "PDF Document"),
                    "chunk_type": "pdf_content",
                    "content_type": "pdf",  # ← KEY: Identifies as PDF content
                    "source_type": "document",
                    "page_number": chunk.get("page_number", 0),
                    "word_count": len(content.split()),
                }

                # Add additional PDF metadata
                if "metadata" in chunk and isinstance(chunk["metadata"], dict):
                    for key, value in chunk["metadata"].items():
                        if key not in metadata:
                            metadata[key] = value

                doc = Document(
                    page_content=content,
                    metadata=metadata
                )
                documents.append(doc)

            except Exception as e:
                logger.warning(f"Error processing PDF chunk: {e}")
                continue

        logger.info(f"Created {len(documents)} documents from PDF chunks")
        return documents

    def _load_existing_vector_store(self) -> Tuple[Optional[FAISS], Dict[str, str]]:
        """Load existing FAISS vector store"""
        if not os.path.exists(self.output_dir):
            logger.info("No existing FAISS store found")
            return None, {}

        try:
            logger.info("Loading existing FAISS vector store...")
            vector_store = FAISS.load_local(
                self.output_dir,
                self.embeddings_model,
                allow_dangerous_deserialization=True
            )

            # Extract document hashes
            existing_hashes = {}
            if hasattr(vector_store.docstore, '_dict'):
                for doc_id, doc in vector_store.docstore._dict.items():
                    chunk_id = doc.metadata.get("chunk_id")
                    if chunk_id:
                        doc_hash = self._calculate_content_hash(doc.page_content, doc.metadata)
                        existing_hashes[chunk_id] = doc_hash

            logger.info(f"Loaded vector store with {len(existing_hashes)} documents")
            return vector_store, existing_hashes

        except Exception as e:
            logger.error(f"Failed to load existing FAISS store: {e}")
            return None, {}

    def _identify_changes(self, documents: List[Document], existing_hashes: Dict[str, str]) -> Tuple[
        List[Document], List[str]]:
        """Identify new and updated documents"""
        new_docs = []
        updated_chunk_ids = []

        for doc in documents:
            chunk_id = doc.metadata.get("chunk_id")
            if not chunk_id:
                new_docs.append(doc)
                continue

            current_hash = self._calculate_content_hash(doc.page_content, doc.metadata)

            if chunk_id not in existing_hashes:
                new_docs.append(doc)
            elif existing_hashes[chunk_id] != current_hash:
                new_docs.append(doc)
                updated_chunk_ids.append(chunk_id)

        return new_docs, updated_chunk_ids

    def _remove_documents_by_chunk_ids(self, vector_store: FAISS, chunk_ids_to_remove: List[str]) -> FAISS:
        """Remove documents from vector store by recreating it"""
        if not chunk_ids_to_remove:
            return vector_store

        try:
            logger.info(f"Removing {len(chunk_ids_to_remove)} updated documents")

            remaining_docs = []
            if hasattr(vector_store.docstore, '_dict'):
                for doc_id, doc in vector_store.docstore._dict.items():
                    chunk_id = doc.metadata.get("chunk_id")
                    if chunk_id not in chunk_ids_to_remove:
                        remaining_docs.append(doc)

            if remaining_docs:
                new_vector_store = FAISS.from_documents(remaining_docs, self.embeddings_model)
                logger.info(f"Recreated vector store with {len(remaining_docs)} remaining documents")
                return new_vector_store
            else:
                return None

        except Exception as e:
            logger.error(f"Error removing documents: {e}")
            return vector_store

    def _save_vector_store_safely(self, vector_store: FAISS) -> bool:
        """Save vector store with backup"""
        backup_dir = f"{self.output_dir}.backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

        try:
            # Backup existing store
            if os.path.exists(self.output_dir):
                import shutil
                shutil.copytree(self.output_dir, backup_dir)
                logger.info(f"Created backup at {backup_dir}")

            # Save new store
            vector_store.save_local(self.output_dir)
            logger.info(f"Vector store saved to {self.output_dir}")

            # Remove backup if save successful
            if os.path.exists(backup_dir):
                import shutil
                shutil.rmtree(backup_dir)

            return True

        except Exception as e:
            logger.error(f"Error saving vector store: {e}")

            # Restore from backup
            if os.path.exists(backup_dir):
                try:
                    import shutil
                    if os.path.exists(self.output_dir):
                        shutil.rmtree(self.output_dir)
                    shutil.move(backup_dir, self.output_dir)
                    logger.info("Restored from backup")
                except Exception as restore_error:
                    logger.error(f"Failed to restore backup: {restore_error}")

            return False

    def create_unified_embeddings(self, limit: Optional[int] = None) -> Optional[FAISS]:
        """Main method: Create unified embeddings from both sources"""
        try:
            logger.info("=" * 60)
            logger.info("Starting UNIFIED embeddings creation (PDF + URLs)")
            logger.info("=" * 60)

            # Load chunks from both sources
            url_chunks = self.load_url_chunks(limit=limit)
            pdf_chunks = self.load_pdf_chunks(limit=limit)

            logger.info(f"Total chunks loaded: {len(url_chunks)} URLs, {len(pdf_chunks)} PDFs")

            # Convert to documents
            url_documents = self.create_documents_from_url_chunks(url_chunks)
            pdf_documents = self.create_documents_from_pdf_chunks(pdf_chunks)

            # Combine all documents
            all_documents = url_documents + pdf_documents
            logger.info(f"Total documents to embed: {len(all_documents)} "
                        f"({len(url_documents)} URLs + {len(pdf_documents)} PDFs)")

            if not all_documents:
                logger.warning("No documents to create embeddings for")
                return None

            # Load existing vector store
            vector_store, existing_hashes = self._load_existing_vector_store()

            # Identify changes
            new_docs, updated_chunk_ids = self._identify_changes(all_documents, existing_hashes)

            logger.info(f"Changes detected: {len(new_docs)} new/updated, {len(updated_chunk_ids)} to remove")

            # Handle updates
            if vector_store is None:
                # First run - create new vector store
                logger.info("Creating new FAISS vector store...")
                vector_store = FAISS.from_documents(all_documents, self.embeddings_model)

                if self._save_vector_store_safely(vector_store):
                    logger.info("✅ Unified vector store created successfully")
                return vector_store

            # Update existing vector store
            changes_made = False

            # Remove updated documents
            if updated_chunk_ids:
                vector_store = self._remove_documents_by_chunk_ids(vector_store, updated_chunk_ids)
                changes_made = True

            # Add new/updated documents
            if new_docs:
                if vector_store is None:
                    vector_store = FAISS.from_documents(new_docs, self.embeddings_model)
                else:
                    for i in range(0, len(new_docs), self.batch_size):
                        batch = new_docs[i:i + self.batch_size]
                        vector_store.add_documents(batch)
                        logger.info(f"Added batch {i // self.batch_size + 1}")
                changes_made = True

            # Save if changes made
            if changes_made:
                if self._save_vector_store_safely(vector_store):
                    logger.info("✅ Unified vector store updated successfully")
                return vector_store
            else:
                logger.info("No changes detected, vector store unchanged")
                return vector_store

        except Exception as e:
            logger.error(f"Error in unified embeddings creation: {e}")
            import traceback
            traceback.print_exc()
            raise

        finally:
            if self.mongo_client:
                self.mongo_client.close()

    def get_vector_store_stats(self) -> Dict:
        """Get statistics about the unified vector store"""
        try:
            if not os.path.exists(self.output_dir):
                return {"exists": False, "document_count": 0}

            vector_store = FAISS.load_local(
                self.output_dir,
                self.embeddings_model,
                allow_dangerous_deserialization=True
            )

            doc_count = len(vector_store.docstore._dict) if hasattr(vector_store.docstore, '_dict') else 0

            # Get content type distribution
            content_types = {"url": 0, "pdf": 0, "other": 0}
            chunk_types = {}

            if hasattr(vector_store.docstore, '_dict'):
                for doc in vector_store.docstore._dict.values():
                    content_type = doc.metadata.get("content_type", "other")
                    content_types[content_type] = content_types.get(content_type, 0) + 1

                    chunk_type = doc.metadata.get("chunk_type", "unknown")
                    chunk_types[chunk_type] = chunk_types.get(chunk_type, 0) + 1

            return {
                "exists": True,
                "total_documents": doc_count,
                "content_type_distribution": content_types,
                "chunk_type_distribution": chunk_types,
                "index_size": vector_store.index.ntotal if hasattr(vector_store, 'index') else 0
            }

        except Exception as e:
            logger.error(f"Error getting vector store stats: {e}")
            return {"exists": False, "error": str(e)}


# Main execution
if __name__ == "__main__":
    from configfile import EMBEDDINGS_FILE

    print("\n" + "=" * 60)
    print(" UNIFIED FAISS EMBEDDINGS (PDF + URLs)")
    print("=" * 60)

    # Create unified embeddings manager
    manager = UnifiedFAISSEmbeddingsManager(
        mongo_config=mongodb,
        embedding_config=embedding_config,
        output_dir=EMBEDDINGS_FILE,
        batch_size=100
    )

    # Create embeddings
    vector_store = manager.create_unified_embeddings()

    if vector_store:
        # Get and display statistics
        stats = manager.get_vector_store_stats()

        print("\n" + "=" * 60)
        print(" EMBEDDING STATISTICS")
        print("=" * 60)
        print(f"Total documents: {stats.get('total_documents', 0)}")
        print(f"\nContent type distribution:")
        for content_type, count in stats.get('content_type_distribution', {}).items():
            print(f"  - {content_type}: {count}")
        print(f"\nChunk type distribution:")
        for chunk_type, count in stats.get('chunk_type_distribution', {}).items():
            print(f"  - {chunk_type}: {count}")
        print(f"\nVector store saved to: {EMBEDDINGS_FILE}")
        print("=" * 60)
        print("✅ SUCCESS: Unified vector store ready!")
    else:
        print("❌ FAILED to create embeddings")