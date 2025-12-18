# database_preprocessing.py - Store processed chunks directly in SQL Server
import glob
import json
import re
from typing import List, Dict, Any
from dataclasses import dataclass
import nltk
from nltk.tokenize import sent_tokenize
import os
import pyodbc
from pymongo import MongoClient
from datetime import datetime, timedelta

from pymongo import MongoClient, ASCENDING
from datetime import datetime
import json
from typing import List, Dict, Any

from configfile import  CONFIG


# Use the paths and settings
preprocessing_config = CONFIG["preprocessing"]
mongodb = CONFIG['mongodb']

#download nltk only once
# nltk.download('punkt')

@dataclass
class TextChunk:
    """structured text chunk for RAG"""
    chunk_id: str
    content: str
    source_url: str
    title: str
    chunk_type: str
    metadata: Dict[str, Any]
    word_count: int

class UniversityTextPreprocessor:
    """Preprocess of university content for RAG"""

    def __init__(self, chunk_size: int = 500, chunk_overlap: int = 50):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

    def clean_text(self, text: str):
        """clean and normalize the text"""
        if not text:
            return ""

        # Remove extra space and normalize
        text = re.sub(r"\s+", " ", text.strip())

        # Remove special characters but keep important punctuation
        # text = re.sub(r"[^a-zA-Z0-9\s\.\!\?\,\:\;\-\(\)]", '', text)
        text = re.sub(r"[^a-zA-Z0-9\s\.\!\?\,\:\;\-\(\)\|\n]", '', text)

        # Remove very short lines(like footer, navigation etc)
        lines = text.split("\n")
        lines = [line.strip() for line in lines if len(line.strip()) > 15]
        # text = ' '.join(lines)
        text = '\n'.join(lines)

        return text

    def extract_university_keywords(self, text: str):
        """extract university keywords"""
        keywords = {
            'programs': [],
            'departments': [],
            'courses': [],
            'requirements': [],
            'contact_info': []
        }

        if not text:
            return keywords

        text_lower = text.lower()

        # extract programs/degree
        program_patterns = [
            r'\b(?:bachelor|master|phd|doctorate|degree|program)\s+(?:of|in)\s+([^,\n\.]{3,30})',
            r'\b(computer science|engineering|business|medicine|law|arts|science)\b',
        ]

        for pattern in program_patterns:
            matches = re.findall(pattern, text_lower)
            keywords['programs'].extend([m.strip() for m in matches if m.strip()])

        # extract departments
        dept_patterns = [
            r'\b(?:department of|school of|college of|faculty of)\s+([^,\n\.]{3,30})',
        ]

        for pattern in dept_patterns:
            matches = re.findall(pattern, text_lower)
            keywords['departments'].extend([m.strip() for m in matches if m.strip()])

        # extract course code
        course_pattern = r'\b[A-Z]{2,4}\s*\d{3,4}\b'
        keywords['courses'] = re.findall(course_pattern, text)

        # extract requirements
        req_pattern = r'\b(?:prerequisite|requirement|required|mandatory)\s*:?\s*([^,\n\.]{5,50})'
        matches = re.findall(req_pattern, text_lower)
        keywords['requirements'] = [m.strip() for m in matches if m.strip()]

        # extract contact info
        email_pattern = r'\b[\w\.-]+@[\w\.-]+\.\w+\b'
        phone_pattern = r'(?:\+?1[-.\s]?)?\(?[0-9]{3}\)?[-.\s]?[0-9]{3}[-.\s]?[0-9]{4}\b'

        keywords['contact_info'].extend(re.findall(email_pattern, text_lower))
        keywords['contact_info'].extend(re.findall(phone_pattern, text_lower))

        # Remove duplicates and clean
        for key in keywords:
            keywords[key] = list(set([item for item in keywords[key] if item and len(item) > 2]))
        return keywords

    def chunk_text_smart(self, text: str):
        """create smart chunks respecting sentence boundaries"""
        if not text or len(text.strip()) < 50:
            return []

        # split into sentences
        try:
            sentences = sent_tokenize(text)
        except:
            sentences = text.split('. ')

        chunks = []
        current_chunk = ""
        current_word_count = 0

        for sentence in sentences:
            sentence_words = len(sentence.split())

            # if adding this sentence would exceed chunk size
            if current_word_count + sentence_words > self.chunk_size and current_chunk:
                chunks.append(current_chunk.strip())

                # start new chunk with overlap
                if self.chunk_overlap > 0:
                    overlap_words = current_chunk.split()[-self.chunk_overlap:]
                    current_chunk = " ".join(overlap_words) + " " + sentence
                    current_word_count = len(overlap_words) + sentence_words
                else:
                    current_chunk = sentence
                    current_word_count = sentence_words
            else:
                current_chunk += " " + sentence if current_chunk else sentence
                current_word_count += sentence_words

        # add the last chunk
        if current_chunk.strip():
            chunks.append(current_chunk.strip())

        return chunks

    def process_single_page(self, page_data):
        """Process a page into universal structured RAG chunks"""
        chunks = []
        chunk_counter = 0

        def add_chunk(content, chunk_type, metadata=None):
            nonlocal chunk_counter, chunks
            if not content or len(content.strip()) < 5:
                return
            chunks.append(TextChunk(
                chunk_id=f"{page_data.url}#{chunk_type}_{chunk_counter}",
                content=content.strip(),
                source_url=page_data.url,
                title=page_data.title or "",
                chunk_type=chunk_type,
                metadata={
                    "chunk_id": f"{page_data.url}#{chunk_type}_{chunk_counter}",
                    "url": page_data.url,
                    "page_title": page_data.title,
                    "chunk_type": chunk_type,
                    **(metadata or {})
                },
                word_count=len(content.split())
            ))
            chunk_counter += 1

        # Title
        if page_data.title:
            add_chunk(self.clean_text(page_data.title), "title")

        # Metadata description
        if page_data.meta_description:
            add_chunk(self.clean_text(page_data.meta_description), "meta_description")

        # Headers + structured sections
        header_sections = self.create_header_content_sections(page_data)
        for sec in header_sections:
            add_chunk(
                f"{sec['header_text']}. {sec['content']}",
                f"section_h{sec['header_level']}",
                {"header_text": sec["header_text"], "header_level": sec["header_level"]}
            )

        # Get remaining paragraphs that are not part of any header section
        remaining_paragraphs = self.get_remaining_paragraphs(page_data, header_sections)

        for p in remaining_paragraphs:
            cleaned = self.clean_text(p)
            if cleaned:
                for chunk in self.chunk_text_smart(cleaned):
                    add_chunk(chunk, "paragraph")


        # FAQ

        if hasattr(page_data, "lists") and page_data.lists:
            for lst in page_data.lists:
                try:
                    for item in lst.get("items", []):
                        if isinstance(item, str):
                            add_chunk(
                                f"{lst.get('context', '')} | {item}",
                                "list_item",
                                {"context": lst.get("context", "")}
                            )
                        elif isinstance(item, dict):  # Handle definition lists
                            term = item.get('term', '')
                            definition = item.get('definition', '')
                            add_chunk(f"{term}: {definition}", "list_item")
                except Exception as e:
                    logger.warning(f"Error processing list: {e}")
                    continue

        if hasattr(page_data, "tables") and page_data.tables:
            for t_index, table in enumerate(page_data.tables):
                headers = table.get("headers", [])
                header_text = " | ".join(headers)

                # Get table context from nearby text
                table_context = table.get("context", "") or table.get("caption", "")

                # Option 1: Create complete table as single chunk (RECOMMENDED)
                if len(table["rows"]) <= 10:  # Small tables - keep together
                    table_rows = []
                    for row in table["rows"]:
                        row_values = " | ".join([cell.get("text", "") for cell in row])
                        table_rows.append(row_values)

                    complete_table = f"Table: {table_context}\n"
                    complete_table += f"Headers: {header_text}\n"
                    complete_table += "\n".join(table_rows)

                    add_chunk(
                        complete_table,
                        "table_complete",
                        {
                            "table_index": t_index,
                            "headers": headers,
                            "row_count": len(table["rows"]),
                            "context": table_context
                        }
                    )

                # Option 2: For large tables - each row includes header
                else:
                    for r_index, row in enumerate(table["rows"]):
                        row_data = {}
                        for i, cell in enumerate(row):
                            if i < len(headers):
                                row_data[headers[i]] = cell.get("text", "")

                        # Format as readable text with labels
                        row_text_parts = [f"{k}: {v}" for k, v in row_data.items() if v]
                        row_text = " | ".join(row_text_parts)

                        # Include context
                        full_content = f"{table_context} - {row_text}" if table_context else row_text

                        add_chunk(
                            full_content,
                            "table_row",
                            {
                                "table_index": t_index,
                                "row_index": r_index,
                                "headers": headers,
                                "context": table_context
                            }
                        )


        if hasattr(page_data, "faq_content") and page_data.faq_content:
            for faq in page_data.faq_content:
                add_chunk(
                    f"Q: {faq['question']} A: {faq['answer']}",
                    "faq",
                    {"source_section": faq.get("source_section", "")}
                )

        # Academic structured extraction
        if hasattr(page_data, "academic_content") and page_data.academic_content:
            for k, v in page_data.academic_content.items():
                for item in v:
                    add_chunk(f"{k}: {item}", "academic")

        # Contact Info
        if hasattr(page_data, "contact_info") and page_data.contact_info:
            for key, values in page_data.contact_info.items():
                for val in values:
                    add_chunk(f"{key}: {val}", "contact")

        # Dates & events
        if hasattr(page_data, "dates_events") and page_data.dates_events:
            for ev in page_data.dates_events:
                ev_type = ev.get("type", "event")
                ev_text = ev.get("text") or ev.get("matched_text") or ev.get("context", "")
                if ev_text:
                    add_chunk(f"{ev_type} | {ev_text}", "event", metadata=ev)

        return chunks

    def create_header_content_sections(self, page_data) -> List[Dict]:
        """Group headers with their following content"""
        sections = []
        all_content = []

        # Add headers with their positions
        for i, header in enumerate(page_data.headers):
            all_content.append({
                'type': 'header',
                'text': header['text'],
                'level': header['level'],
                'index': i,
                'original_index': i
            })

        # Add paragraphs
        for i, paragraph in enumerate(page_data.paragraphs):
            all_content.append({
                'type': 'paragraph',
                'text': paragraph,
                'index': len(page_data.headers) + i,
                'original_index': i
            })

        all_content.sort(key=lambda x: x['index'])
        current_section = None

        for item in all_content:
            if item['type'] == 'header':
                if current_section and current_section['content_parts']:
                    content = f"{current_section['header_text']}. " + \
                              " ".join(current_section['content_parts'])

                    sections.append({
                        'header_text': current_section['header_text'],
                        'header_level': current_section['header_level'],
                        'content': self.clean_text(content)
                    })

                current_section = {
                    'header_text': item['text'],
                    'header_level': item['level'],
                    'content_parts': []
                }

            elif item['type'] == 'paragraph' and current_section:
                cleaned_para = self.clean_text(item['text'])
                if cleaned_para and len(cleaned_para.split()) > 5:
                    current_section['content_parts'].append(cleaned_para)

        if current_section and current_section['content_parts']:
            content = f"{current_section['header_text']}. " + \
                      " ".join(current_section['content_parts'])

            sections.append({
                'header_text': current_section['header_text'],
                'header_level': current_section['header_level'],
                'content': self.clean_text(content)
            })

        return sections

    def get_remaining_paragraphs(self, page_data, header_sections) -> List[str]:
        """Get paragraphs that weren't grouped under any header"""
        used_paragraphs = set()

        for section in header_sections:
            for paragraph in page_data.paragraphs:
                if paragraph in section['content']:
                    used_paragraphs.add(paragraph)

        remaining = []
        for paragraph in page_data.paragraphs:
            if paragraph not in used_paragraphs:
                remaining.append(paragraph)

        return remaining


class DatabaseChunkManager:
    """Manage processed chunks in MongoDB"""

    def __init__(self, mongo_uri: str = mongodb['host'], db_name: str = mongodb['database']):
        self.client = MongoClient(mongo_uri)
        self.db = self.client[db_name]
        self.chunks = self.db["processed_chunks"]
        self.sessions = self.db["processing_sessions"]

        # Create indexes (like SQL)
        self.chunks.create_index([("source_url", ASCENDING)])
        self.chunks.create_index([("chunk_type", ASCENDING)])
        self.chunks.create_index([("processed_at", ASCENDING)])
        self.chunks.create_index([("source_url", ASCENDING), ("chunk_type", ASCENDING)])
        self.chunks.create_index([("metadata.page_title", "text")])  # For text search

        self.processed_urls = self._load_processed_urls()

    def _load_processed_urls(self) -> set:
        """Load already processed URLs from MongoDB"""
        try:
            urls = {doc["source_url"] for doc in self.chunks.find({}, {"source_url": 1})}
            print(f"Found {len(urls)} already processed URLs in MongoDB")
            return urls
        except Exception as e:
            print(f"Error loading processed URLs: {e}")
            return set()

    def should_process_page(self, page_data) -> bool:
        """Check if page needs processing"""
        url = getattr(page_data, "url", "")
        return url and url not in self.processed_urls

    def save_chunks_to_database(self, chunks: List[Any]) -> Dict[str, int]:
        """Insert or update processed chunks into MongoDB"""
        if not chunks:
            return {"created": 0, "updated": 0}

        created_count, updated_count = 0, 0

        try:
            for chunk in chunks:
                existing = self.chunks.find_one({"chunk_id": chunk.chunk_id})

                if existing:
                    self.chunks.update_one(
                        {"chunk_id": chunk.chunk_id},
                        {"$set": {
                            "content": chunk.content,
                            "title": chunk.title,
                            "chunk_type": chunk.chunk_type,
                            "metadata": chunk.metadata,
                            "word_count": chunk.word_count,
                            "processed_at": datetime.now(),
                            "updated_at": datetime.now()
                        }}
                    )
                    updated_count += 1
                else:
                    self.chunks.insert_one({
                        "chunk_id": chunk.chunk_id,
                        "content": chunk.content,
                        "source_url": chunk.source_url,
                        "title": chunk.title,
                        "chunk_type": chunk.chunk_type,
                        "metadata": chunk.metadata,
                        "word_count": chunk.word_count,
                        "processed_at": datetime.now(),
                        "created_at": datetime.now(),
                        "updated_at": datetime.now()
                    })
                    created_count += 1

                self.processed_urls.add(chunk.source_url)

            print(f"MongoDB: {created_count} chunks created, {updated_count} chunks updated")
            return {"created": created_count, "updated": updated_count}

        except Exception as e:
            print(f"Error saving chunks to MongoDB: {e}")
            return {"created": 0, "updated": 0}

    def save_processing_session(self, session_data: Dict):
        """Save processing session into MongoDB"""
        try:
            self.sessions.insert_one({
                "session_id": session_data["session_id"],
                "start_time": session_data["start_time"],
                "end_time": session_data["end_time"],
                "pages_processed": session_data["pages_processed"],
                "pages_skipped": session_data["pages_skipped"],
                "chunks_created": session_data["chunks_created"],
                "chunks_updated": session_data["chunks_updated"],
                "total_chunks": session_data["total_chunks"],
                "saved_at": datetime.utcnow()
            })
        except Exception as e:
            print(f"Error saving session: {e}")

    def get_chunk_statistics(self) -> Dict[str, Any]:
        """Aggregate statistics from MongoDB chunks collection"""
        try:
            total_chunks = self.chunks.count_documents({})
            unique_sources = len(self.chunks.distinct("source_url"))

            # Chunks by type
            pipeline = [
                {"$group": {"_id": "$chunk_type", "count": {"$sum": 1}}},
                {"$sort": {"count": -1}}
            ]
            chunk_types = {doc["_id"]: doc["count"] for doc in self.chunks.aggregate(pipeline)}

            # Word count stats
            pipeline = [
                {"$match": {"word_count": {"$gt": 0}}},
                {"$group": {
                    "_id": None,
                    "avg": {"$avg": "$word_count"},
                    "min": {"$min": "$word_count"},
                    "max": {"$max": "$word_count"},
                }}
            ]
            wc_stats = list(self.chunks.aggregate(pipeline))
            avg_words, min_words, max_words = (0, 0, 0)
            if wc_stats:
                avg_words = round(wc_stats[0]["avg"], 1)
                min_words = wc_stats[0]["min"]
                max_words = wc_stats[0]["max"]

            # Recent activity (last 7 days)
            cutoff = datetime.utcnow() - timedelta(days=7)
            recent_chunks = self.chunks.count_documents({"processed_at": {"$gte": cutoff}})

            return {
                "total_chunks": total_chunks,
                "chunk_types": chunk_types,
                "unique_source_pages": unique_sources,
                "average_words_per_chunk": avg_words,
                "min_words": min_words,
                "max_words": max_words,
                "chunks_last_7_days": recent_chunks
            }

        except Exception as e:
            print(f"Error getting chunk statistics from MongoDB: {e}")
            return {}

if __name__ == "__main__":
    print("=== Database-Based Incremental Preprocessing (MongoDB) ===")

    # Initialize database chunk manager
    chunk_manager = DatabaseChunkManager()

    # Session tracking
    session_id = datetime.now().strftime('%Y%m%d_%H%M%S')
    start_time = datetime.now()

    all_new_chunks = []
    processed_count = 0
    skipped_count = 0

    # Fetch crawl data directly from MongoDB
    try:

        crawled_data = list(chunk_manager.db["page_content"].find({}, {
            "url": 1,
            "title": 1,
            "meta_description": 1,
            "depth": 1,
            "parent_url": 1,
            "headers": 1,
            "paragraphs": 1,
            "tables": 1,
            "lists": 1,
            "faq_content": 1,
            "academic_content": 1,
            "contact_info": 1,
            "dates_events": 1,
            "structured_data": 1,
            "semantic_sections": 1
        }))

        # Convert None to safe defaults
        for item in crawled_data:
            item["title"] = item.get("title", "") or ""
            item["meta_description"] = item.get("meta_description", "") or ""
            item["depth"] = item.get("depth", 0) or 0
            item["parent_url"] = item.get("parent_url", "") or ""
            item["headers"] = item.get("headers", []) or []
            item["paragraphs"] = item.get("paragraphs", []) or []

            # NEW defaults:
            item["tables"] = item.get("tables", []) or []
            item["lists"] = item.get("lists", []) or []
            item["faq_content"] = item.get("faq_content", []) or []
            item["academic_content"] = item.get("academic_content", {}) or {}
            item["contact_info"] = item.get("contact_info", {}) or {}
            item["dates_events"] = item.get("dates_events", []) or []
            item["structured_data"] = item.get("structured_data", []) or []
            item["semantic_sections"] = item.get("semantic_sections", []) or []

        print(f"Fetched {len(crawled_data)} pages from MongoDB")

    except Exception as e:
        print(f"Error fetching crawled data: {e}")
        crawled_data = []

    # Initialize preprocessor
    preprocessor = UniversityTextPreprocessor(
        chunk_size=preprocessing_config['chunk_size'],
        chunk_overlap=preprocessing_config['chunk_overlap']
    )

    # Process each page
    from types import SimpleNamespace

    for item in crawled_data:
        try:
            page = SimpleNamespace(**item)

            if chunk_manager.should_process_page(page):
                try:
                    page_chunks = preprocessor.process_single_page(page)
                    all_new_chunks.extend(page_chunks)
                    processed_count += 1

                    if processed_count % 10 == 0:
                        print(f"Processed {processed_count} new pages")
                except Exception as e:
                    print(f"Error processing {getattr(page, 'url', 'unknown')}: {e}")
            else:
                skipped_count += 1
        except Exception as e:
            print(f"Error creating page object: {e}")
            continue

    # Save chunks to MongoDB
    save_results = chunk_manager.save_chunks_to_database(all_new_chunks)
    end_time = datetime.now()

    # Save session information
    session_data = {
        "session_id": session_id,
        "start_time": start_time,
        "end_time": end_time,
        "pages_processed": processed_count,
        "pages_skipped": skipped_count,
        "chunks_created": save_results["created"],
        "chunks_updated": save_results["updated"],
        "total_chunks": len(all_new_chunks)
    }
    chunk_manager.save_processing_session(session_data)

    # Get and display statistics
    stats = chunk_manager.get_chunk_statistics()

    print(f"\n=== Processing Results ===")
    print(f"Session ID: {session_id}")
    print(f"New pages processed: {processed_count}")
    print(f"Pages skipped: {skipped_count}")
    print(f"Chunks created: {save_results['created']}")
    print(f"Chunks updated: {save_results['updated']}")

    print(f"\n=== MongoDB Statistics ===")
    print(f"Total chunks in database: {stats.get('total_chunks', 0)}")
    print(f"Unique source pages: {stats.get('unique_source_pages', 0)}")
    print(f"Average words per chunk: {stats.get('average_words_per_chunk', 0)}")
    print(f"Chunk types: {stats.get('chunk_types', {})}")
    print(f"Recent activity (7 days): {stats.get('chunks_last_7_days', 0)} chunks")

    print(f"\nSuccess! All chunks stored in MongoDB.")
    print(f"Database: {chunk_manager.db.name}")
