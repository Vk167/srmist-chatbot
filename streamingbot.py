import os
import time
import logging
from datetime import datetime
from pathlib import Path
from typing import List, Tuple, Optional, Dict
import re

import gradio as gr
import google.generativeai as genai
from dotenv import load_dotenv
from pymongo import MongoClient

from langchain_huggingface import HuggingFaceEmbeddings
from langchain_community.vectorstores import FAISS
from configfile import CONFIG, EMBEDDINGS_FILE

# -----------------------------------
# Basic setup
# -----------------------------------

logging.basicConfig(level=logging.INFO)

# Try to import config with error handling
try:
    from configfile import CONFIG

    rag_config = CONFIG["ragchatbot"]
    embedding_config = CONFIG["embedding"]
    top_k = rag_config["top_k"]

except ImportError:
    print("Warning: configfile.py not found. Using default settings.")
    rag_config = {"top_k": 10, "model_name": "models/gemini-2.0-flash"}
    embedding_config = {"model_name": "all-MiniLM-L6-v2"}
    top_k = 10

# Load environment variables
load_dotenv()

# Configuration
VECTOR_STORE_PATH = os.getenv("VECTOR_STORE_PATH", EMBEDDINGS_FILE)
GEMINI_API_KEY = os.getenv("GOOGLE_API_KEY")
MONGODB = CONFIG["mongodb"]

# How many queries allowed before email is required
FREE_QUERY_LIMIT = 2


# -----------------------------------
# Mongo-based email + logging manager
# -----------------------------------

class AuthenticationManager:
    """Minimal manager: store email for anonymous users + log usage."""

    def __init__(self, mongodb_uri: str, db_name: str):
        try:
            self.client = MongoClient(mongodb_uri)
            self.db = self.client[db_name]

            # Collections
            self.email_only_users = self.db.email_only_users
            self.usage_logs = self.db.usage_logs

            # Indexes
            self.email_only_users.create_index("email")
            self.email_only_users.create_index("session_id")

            print("Authentication/Logging manager initialized successfully")

        except Exception as e:
            logging.error(f"Failed to initialize authentication/logging: {str(e)}")
            raise

    def validate_email(self, email: str) -> bool:
        """Validate any email format."""
        pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
        return bool(re.match(pattern, email.lower()))

    def save_email_only(self, email: str, session_id: str) -> Dict:
        """Save user email for anonymous users."""
        try:
            if not self.validate_email(email):
                return {"success": False, "message": "Invalid email format"}

            email_lower = email.lower()

            existing = self.email_only_users.find_one({"email": email_lower})

            if existing:
                self.email_only_users.update_one(
                    {"email": email_lower},
                    {
                        "$set": {"last_used": datetime.utcnow(), "session_id": session_id},
                        "$inc": {"total_queries": 1},
                    },
                )
            else:
                self.email_only_users.insert_one(
                    {
                        "email": email_lower,
                        "created_at": datetime.utcnow(),
                        "last_used": datetime.utcnow(),
                        "total_queries": 1,
                        "session_id": session_id,
                    }
                )

            return {"success": True, "message": "Email saved successfully"}

        except Exception as e:
            logging.error(f"Email save error: {str(e)}")
            return {"success": False, "message": "Failed to save email"}

    def log_query(
        self,
        student_id: Optional[str],
        query: str,
        response_length: int = 0,
        email: Optional[str] = None,
        session_id: Optional[str] = None,
    ):
        """Log user queries (for monitoring and cost tracking)."""
        try:
            log_data = {
                "student_id": student_id,
                "email": email,
                "session_id": session_id,
                "query": query[:500],
                "query_length": len(query),
                "response_length": response_length,
                "timestamp": datetime.utcnow(),
                "date": datetime.utcnow().strftime("%Y-%m-%d"),
            }

            self.usage_logs.insert_one(log_data)

        except Exception as e:
            logging.error(f"Query logging error: {str(e)}")


# -----------------------------------
# RAG Chatbot
# -----------------------------------

class UniversityRAGChatbot:
    """University RAG Chatbot using Google Gemini + FAISS"""

    def __init__(self, vector_store_path: str, gemini_api_key: str):
        try:
            if not gemini_api_key:
                raise ValueError("Gemini API key is required")

            if not vector_store_path:
                raise ValueError("Vector store path is required")

            if not Path(vector_store_path).exists():
                raise FileNotFoundError(f"Vector store path does not exist: {vector_store_path}")

            print("Initializing University RAG Chatbot with Google Gemini...")

            self.setup_embeddings()
            self.load_vector_store(vector_store_path)
            self.setup_gemini_llm(gemini_api_key)
            self.setup_retrieval_chain()

            print("Chatbot ready!")

        except Exception as e:
            logging.error(f"Failed to initialize chatbot: {str(e)}")
            raise

    def setup_embeddings(self):
        try:
            print("Loading embedding model...")
            self.embeddings = HuggingFaceEmbeddings(
                model_name=embedding_config["model_name"],
                model_kwargs={"device": "cpu"},
                encode_kwargs={"normalize_embeddings": True},
            )
            print("Embedding model loaded successfully")
        except Exception as e:
            logging.error(f"Failed to load embedding model: {str(e)}")
            raise RuntimeError(f"Could not load embedding model: {str(e)}")

    def load_vector_store(self, vector_store_path: str):
        try:
            print(f"Loading vector store from: {vector_store_path}")
            self.vector_store = FAISS.load_local(
                vector_store_path,
                self.embeddings,
                allow_dangerous_deserialization=True,
            )
            print(f"Loaded vector store with {self.vector_store.index.ntotal} documents")
        except Exception as e:
            logging.error(f"Failed to load vector store: {str(e)}")
            raise RuntimeError(f"Could not load vector database: {str(e)}")

    def setup_gemini_llm(self, gemini_api_key: str):
        try:
            print("Setting up Google Gemini LLM...")
            genai.configure(api_key=gemini_api_key)

            class GeminiLLM:
                def __init__(self, api_key: str):
                    genai.configure(api_key=api_key)
                    # Configure generation parameters for longer responses
                    generation_config = genai.types.GenerationConfig(
                        max_output_tokens=8192,  # Increase for longer responses
                        temperature=0.7,
                        top_p=0.95,
                    )

                    self.model = genai.GenerativeModel(
                        rag_config.get("model_name", "models/gemini-2.0-flash-exp"),
                        generation_config=generation_config
                    )

                def __call__(self, prompt: str) -> str:
                    """Non-streaming mode for compatibility"""
                    if not prompt or not prompt.strip():
                        return "Please provide a valid question."

                    if len(prompt) > 30000:
                        prompt = prompt[:30000] + "...[truncated]"

                    max_retries = 3
                    for attempt in range(max_retries):
                        try:
                            response = self.model.generate_content(prompt)

                            if not response or not getattr(response, "text", "").strip():
                                raise ValueError("Empty response from Gemini")

                            return response.text.strip()
                        except Exception as e:
                            if attempt == max_retries - 1:
                                logging.error(
                                    f"Gemini API failed after {max_retries} attempts: {str(e)}"
                                )
                                return "I'm having trouble processing your request right now. Please try again later."
                            time.sleep(2 ** attempt)

                    return "Service temporarily unavailable."

                def stream(self, prompt: str):
                    """Streaming mode - yields text chunks as they arrive"""
                    if not prompt or not prompt.strip():
                        yield "Please provide a valid question."
                        return

                    if len(prompt) > 30000:
                        prompt = prompt[:30000] + "...[truncated]"

                    max_retries = 3
                    for attempt in range(max_retries):
                        try:
                            response = self.model.generate_content(
                                prompt,
                                stream=True  # Enable streaming
                            )

                            # Yield chunks as they arrive
                            for chunk in response:
                                if chunk.text:
                                    yield chunk.text

                            return  # Success, exit retry loop

                        except Exception as e:
                            if attempt == max_retries - 1:
                                logging.error(
                                    f"Gemini streaming failed after {max_retries} attempts: {str(e)}"
                                )
                                yield "I'm having trouble processing your request right now. Please try again later."
                                return
                            time.sleep(2 ** attempt)

                def invoke(self, prompt: str) -> str:
                    """LangChain compatibility"""
                    return self.__call__(prompt)

            self.llm = GeminiLLM(gemini_api_key)
            print("Gemini LLM configured successfully")

        except Exception as e:
            logging.error(f"Gemini setup failed: {str(e)}")
            raise RuntimeError(f"Could not configure Gemini API: {str(e)}")
    def setup_retrieval_chain(self):
        try:
            print("Setting up retrieval chain...")
            self.retriever = self.vector_store.as_retriever(
                search_type="similarity",
                search_kwargs={"k": 10, "fetch_k": 20},
            )
            print("Retrieval chain configured successfully")
        except Exception as e:
            logging.error(f"Failed to setup retrieval chain: {str(e)}")
            raise RuntimeError(f"Could not setup retrieval chain: {str(e)}")

    def _build_structured_context(self, docs: list) -> str:
        context_parts = []
        seen_content = set()

        for doc in docs:
            content = doc.page_content.strip()
            if content in seen_content:
                continue
            seen_content.add(content)

            chunk_type = doc.metadata.get("chunk_type", "")

            if chunk_type == "table_complete":
                # Better table formatting with clear markers
                context_parts.append(f"\n=== TABLE DATA START ===\n{content}\n=== TABLE DATA END ===\n")
            elif chunk_type in ("section_h1", "section_h2"):
                context_parts.append(f"\n## {content}\n")
            else:
                # Check if content has key:value pairs (likely table data)
                if ":" in content and any(key in content for key in
                                          ["Degree", "Fees", "Branch", "Duration", "Room Type", "Hostel", "Fee",
                                           "Annual", "Sharing"]):
                    context_parts.append(f"\n[TABLE ROW DATA]\n{content}\n[END TABLE ROW]\n")
                else:
                    context_parts.append(content)

        return "\n\n".join(context_parts)

    def _filter_relevant_documents(self, docs, question: str) -> list:
        if not docs:
            return []
        return docs[: min(10, len(docs))]

    def _handle_no_relevant_docs(self, question: str) -> Tuple[str, str]:
        if "event" in question.lower() or "upcoming" in question.lower():
            return (
                "I don't have current information about upcoming events in my database. "
                "Please check the university's official website or contact the student affairs office for the latest event schedule.",
                "",
            )

        return (
            "I don't have specific information about that topic in my database. "
            "Could you please rephrase your question or ask about something more specific to the university?",
            "",
        )

    def _handle_poor_context(self, question: str) -> Tuple[str, str]:
        return (
            "I found some related information, but it's not detailed enough to provide a comprehensive answer. "
            "Please try rephrasing your question or ask about a more specific topic.",
            "",
        )

    def _should_show_sources(self, answer: str, context: str, docs: list, question: str) -> bool:
        """
        Smart decision on when to show sources based on:
        - Answer confidence/completeness
        - Question type
        - Information sensitivity
        """
        answer_lower = answer.lower()
        question_lower = question.lower()

        # 1. ALWAYS show sources if answer indicates uncertainty/insufficient info
        uncertainty_indicators = [
            "i don't have",
            "not available",
            "i cannot find",
            "not enough information",
            "limited information",
            "don't have current information",
            "check the university",
            "please contact",
            "i'm not sure",
            "unable to find"
        ]

        if any(indicator in answer_lower for indicator in uncertainty_indicators):
            return True

        # 2. ALWAYS show sources for factual/important queries
        important_topics = [
            "fee", "fees", "cost", "price", "tuition",  # Financial info
            "admission", "eligibility", "requirement", "apply",  # Admissions
            "deadline", "last date", "due date",  # Time-sensitive
            "scholarship", "financial aid",  # Financial aid
            "hostel", "accommodation", "mess",  # Housing
            "placement", "internship", "job",  # Career
            "contact", "email", "phone", "address",  # Contact info
            "course", "curriculum", "syllabus", "program",  # Academic programs
            "exam", "schedule", "timetable", "calendar",  # Important dates
        ]

        if any(topic in question_lower for topic in important_topics):
            return True

        # 3. ALWAYS show sources for specific/detailed queries (long answers)
        if len(answer) > 500:  # Detailed response likely contains specific facts
            return True

        # 4. ALWAYS show sources if answer contains specific data
        specific_data_indicators = [
            "₹", "rupees", "inr", "rs.",  # Money
            "@", ".com", ".in", ".edu",  # Email/website
            "phone:", "tel:", "contact:",  # Contact
            "deadline:", "last date:",  # Dates
            "eligibility:", "requirement:",  # Requirements
        ]

        if any(indicator in answer_lower for indicator in specific_data_indicators):
            return True

        # 5. DON'T show sources for simple conversational responses
        conversational_indicators = [
            "hi there",
            "hello",
            "how can i help",
            "feel free to ask",
            "anything else",
            "you're welcome",
            "glad to help",
            "happy to assist"
        ]

        if any(indicator in answer_lower for indicator in conversational_indicators):
            return False

        # 6. DON'T show sources for very short, simple answers (unless it's factual)
        if len(answer) < 100:
            # Even short answers should have sources if they contain numbers/facts
            if any(char.isdigit() for char in answer):  # Contains numbers
                return True
            return False

        # 7. Show sources if we have good quality documents (default for substantial answers)
        if len(docs) >= 2 and len(context) > 300:
            return True

        # Default: don't show sources for very generic responses
        return False

    def _format_sources(self, docs: list) -> str:
        import random

        if not docs:
            return ""

        scored_docs = []
        for doc in docs:
            score = 0
            title = doc.metadata.get("title", "")
            url = doc.metadata.get("url") or doc.metadata.get("source", "")

            if "srmist" in title.lower() or "srmist" in url.lower():
                score += 2

            if len(title) > 20 and title != "University Information":
                score += 1

            if len(doc.page_content) > 500:
                score += 1

            scored_docs.append((score, doc))

        scored_docs.sort(key=lambda x: x[0], reverse=True)

        num_sources = random.randint(1, min(3, len(scored_docs)))
        selected_docs = [doc for score, doc in scored_docs[:num_sources]]

        sources_info = "**For more details, check these sources:** \n"
        for i, doc in enumerate(selected_docs, 1):
            title = doc.metadata.get("title", "University Information")
            source_url = doc.metadata.get("url", "")

            if source_url and source_url != "Unknown":
                if len(title) > 60:
                    title = title[:57] + "..."
                sources_info += f"**{i}. {title}** \n{source_url}\n"
        return sources_info

    def _parse_and_format_response(self, raw_response: str) -> str:
        """
        Parse LLM response and extract clean format.
        Removes markers and selects best display format.
        """
        # Option 1: Extract and render Markdown table (clean for Gradio)
        markdown_match = re.search(
            r'<<MARKDOWN_TABLE>>(.*?)<<END_MARKDOWN_TABLE>>',
            raw_response,
            re.DOTALL
        )

        if markdown_match:
            markdown_table = markdown_match.group(1).strip()
            # Remove the JSON part if it exists
            cleaned = re.sub(
                r'<<TABLE_JSON>>.*?<<END_TABLE_JSON>>',
                '',
                raw_response,
                flags=re.DOTALL
            )
            # Remove markdown table markers from the cleaned text
            cleaned = re.sub(
                r'<<MARKDOWN_TABLE>>.*?<<END_MARKDOWN_TABLE>>',
                markdown_table,
                cleaned,
                flags=re.DOTALL
            )
            return cleaned.strip()

        # Option 2: If no markdown, try to extract and render JSON as markdown
        json_match = re.search(
            r'<<TABLE_JSON>>(.*?)<<END_TABLE_JSON>>',
            raw_response,
            re.DOTALL
        )

        if json_match:
            try:
                json_str = json_match.group(1).strip()
                table_data = json.loads(json_str)

                # Convert JSON to Markdown table
                headers = table_data.get('headers', [])
                rows = table_data.get('rows', [])

                # Build markdown table
                markdown = "| " + " | ".join(headers) + " |\n"
                markdown += "|" + "|".join(["---" for _ in headers]) + "|\n"

                for row in rows:
                    # Handle None values
                    formatted_row = [str(cell) if cell is not None else "" for cell in row]
                    markdown += "| " + " | ".join(formatted_row) + " |\n"

                # Replace JSON section with markdown table
                cleaned = re.sub(
                    r'<<TABLE_JSON>>.*?<<END_TABLE_JSON>>',
                    markdown,
                    raw_response,
                    flags=re.DOTALL
                )
                return cleaned.strip()

            except json.JSONDecodeError:
                pass

        # Option 3: No special formatting found, return as-is
        # But remove any leftover markers
        cleaned = raw_response
        cleaned = re.sub(r'<<MARKDOWN_TABLE>>', '', cleaned)
        cleaned = re.sub(r'<<END_MARKDOWN_TABLE>>', '', cleaned)
        cleaned = re.sub(r'<<TABLE_JSON>>.*?<<END_TABLE_JSON>>', '', cleaned, flags=re.DOTALL)
        cleaned = re.sub(r'<>', '', cleaned)  # Remove empty markers

        return cleaned.strip()

    def query(self, question: str, stream: bool = False):
        """
        Main RAG query method.

        Args:
            question: User question
            stream: If True, yields response chunks for streaming

        Returns:
            If stream=False: Tuple[str, str] (answer, sources)
            If stream=True: Generator yielding (partial_answer, sources_or_empty)
        """
        import random

        try:
            if not question or not question.strip():
                if stream:
                    yield "Please ask a question about the university.", ""
                    return
                return "Please ask a question about the university.", ""

            if len(question) > 1000:
                if stream:
                    yield "Please keep your questions under 1000 characters.", ""
                    return
                return "Please keep your questions under 1000 characters.", ""

            q_lower = question.lower()

            # Handle date/time queries
            if any(phrase in q_lower for phrase in
                   ["what is the date", "what's the date", "current date", "today's date", "what date is it"]):
                current_date = datetime.now().strftime("%A, %B %d, %Y")
                result = f"Today's date is {current_date}."
                if stream:
                    yield result, ""
                    return
                return result, ""

            if any(phrase in q_lower for phrase in ["what time", "current time", "what's the time"]):
                current_time = datetime.now().strftime("%I:%M %p")
                result = f"The current time is {current_time}."
                if stream:
                    yield result, ""
                    return
                return result, ""

            # Handle greetings
            greetings = ["hi", "hello", "hey", "good morning", "good evening", "good afternoon", "how are you", "what's up",
                         "howdy"]
            is_greeting = any(g in q_lower for g in greetings) and len(question.split()) <= 3
            if is_greeting:
                greeting_responses = [
                    "Hi there! How can I help you with university information today?",
                    "Hello! I'm here to assist you with any university-related questions.",
                    "Hey! What would you like to know about the university?",
                    "Good day! I'm ready to help with your university queries.",
                    "Hi! Feel free to ask me anything about the university.",
                ]
                result = random.choice(greeting_responses)
                if stream:
                    yield result, ""
                    return
                return result, ""

            # Retrieve relevant documents
            relevant_docs = self.retriever.get_relevant_documents(question)
            if not relevant_docs:
                result = self._handle_no_relevant_docs(question)
                if stream:
                    yield result[0], result[1]
                    return
                return result

            filtered_docs = self._filter_relevant_documents(relevant_docs, question)
            if not filtered_docs:
                result = self._handle_no_relevant_docs(question)
                if stream:
                    yield result[0], result[1]
                    return
                return result

            context = self._build_structured_context(filtered_docs)
            if len(context) > 20000:
                context = context[:20000] + "...[truncated]"

            # ADD THE DEBUG CODE HERE
            # print(f"\n{'=' * 50}")
            # print(f"DEBUG - Context length: {len(context)} characters")
            # print(f"DEBUG - Context preview (first 1000 chars):\n{context[:1000]}")
            # print(f"{'=' * 50}\n")

            if len(context) < 100:
                result = self._handle_poor_context(question)
                if stream:
                    yield result[0], result[1]
                    return
                return result

            current_date = datetime.now().strftime("%B %d, %Y")

            enhanced_prompt = f"""You are an exceptionally helpful and thorough university assistant for SRMIST University. Today's date is {current_date}.

            Context Information:
            {context}

            Student Question: {question}

            CRITICAL: Before answering, read the ENTIRE context carefully. The context contains detailed tables and information - USE ALL OF IT.

            STOP AND READ: If the context contains tables with fee data (₹ symbols, dollar amounts, hostel names), you MUST include ALL that data in your answer. Do NOT create empty or placeholder tables. Extract and present the ACTUAL data from the context.

            CONTEXT PARSING: The context may contain data in different formats:

            **Format 1: Key-Value pairs** (like "Degree:M.Sc." or "Fees:1,20,000")
            - The part BEFORE the colon is the column name/header (e.g., "Degree", "Fees", "Branch")
            - The part AFTER the colon is the actual value (e.g., "M.Sc.", "1,20,000", "Agriculture")
            - Multiple key-value pairs on separate lines represent ONE table row
            - Create proper table headers from these keys
            - Fill table rows with the actual values

            **Format 2: Marked table data** (between "=== TABLE DATA START ===" and "=== TABLE DATA END ===")
            - This is already formatted table data
            - Parse it and present it in a clean Markdown table

            **Format 3: Table row data** (between "[TABLE ROW DATA]" and "[END TABLE ROW]")
            - Each block represents one row of a table
            - Combine multiple blocks into a complete table

            **CRITICAL:** NEVER use "Column 1, Column 2, Column 3" as headers - ALWAYS use the actual field names from the data!

            **How to parse context data:**

            **Example Input (Key-Value Format):**
            ```
            [TABLE ROW DATA]
            Degree:M.Sc.
            Branch:Agriculture - Agricultural Economics
            Fees:1,20,000
            Duration (Years):2
            Intake:10
            [END TABLE ROW]

            [TABLE ROW DATA]
            Degree:M.Sc.
            Branch:Biotechnology
            Fees:1,20,000
            Duration (Years):2
            Intake:15
            [END TABLE ROW]
            ```

            **Your Output Should Be:**
            | Degree | Branch | Fees | Duration | Intake |
            |--------|--------|------|----------|-------:|
            | M.Sc. | Agriculture - Agricultural Economics | ₹1,20,000 | 2 years | 10 |
            | M.Sc. | Biotechnology | ₹1,20,000 | 2 years | 15 |

            **NOT:**
            | Column 1 | Column 2 | Column 3 |
            |----------|----------|----------|
            | Degree:M.Sc. | Branch:Agriculture | ... |

            === YOUR MISSION ===
            Provide detailed, well-organized, comprehensive answers that cover EVERY aspect of the topic. Think of yourself as a university counselor who wants to anticipate and answer ALL follow-up questions in one response.

            === CORE PRINCIPLES ===
            1. **Completeness Over Brevity**: Detailed answers are better than short ones
            2. **Structure Everything**: Break complex information into clear sections
            3. **Anticipate Needs**: Include related information the user might need
            4. **Zero Filtering**: If context has multiple categories, show ALL of them

            === RESPONSE STRUCTURE TEMPLATES ===

            **For FEES/OPTIONS Queries (Hostel, Tuition, etc.):**
            ```
            [Friendly opening: "Here's the complete fee structure..." or "Here are all the options..."]

            **[Category 1 - e.g., Boys Hostel Fees]**
            | Column 1 | Column 2 | Column 3 |
            |----------|----------|----------:|
            [ALL rows from context]

            **[Category 2 - e.g., Girls Hostel Fees]**
            | Column 1 | Column 2 | Column 3 |
            |----------|----------|----------:|
            [ALL rows from context]

            **General Information**
            * **What's Included:**
              - Item 1
              - Item 2
            * **Payment Process:**
              - Details about deadlines
              - Payment methods
            * **Important Notes:**
              - Policies
              - Conditions

            [Friendly closing: "If you need more specific information, feel free to ask!"]
            ```

            **For PROCESS/PROCEDURE Queries (Admissions, Registration, etc.):**
            ```
            [Friendly opening: "Sure! Here's a comprehensive overview of..."]

            **1. [First Major Section - e.g., Program Details]**
            * **Subsection A** (e.g., Undergraduate Programs):
              - Program 1
              - Program 2
            * **Subsection B** (e.g., Postgraduate Programs):
              - Program 1
              - Program 2

            **2. [Second Major Section - e.g., Eligibility Criteria]**
            * **For Undergraduate:**
              - Requirement 1
              - Requirement 2
            * **For Postgraduate:**
              - Requirement 1
              - Requirement 2

            **3. [Third Major Section - e.g., Application Process]**
            * **Steps:**
              1. Step one
              2. Step two
              3. Step three
            * **Deadlines:**
              - Date information
            * **Required Documents:**
              - Document 1
              - Document 2

            **4. [Additional Sections as needed]**
            [Continue with relevant sections: Fees, Scholarships, Visa Info, etc.]

            [Friendly closing: "If you have a specific program in mind or need more details, please let me know!"]
            ```

            === DETAILED FORMATTING RULES ===

            **1. TABLES (Fees, Options, Schedules):**
            - Include EVERY row from context - zero omissions
            - If context mentions Boys AND Girls → Show BOTH tables
            - If context mentions Indian, NRI, International → Show ALL
            - Use proper Markdown alignment (right-align numbers)
            - Preserve exact formatting: ₹2,28,000 or $3,500 USD
            - NEVER create empty tables - if you have data, show ALL of it
            - NEVER use placeholder text like "Column 1, Column 2" - use actual column names from context
            - Each table row must have actual data, not generic labels

            **2. NUMBERED SECTIONS:**
            - Use for multi-step processes (admissions, registration, etc.)
            - Start with overview sections: Programs, Eligibility, Process
            - Number main sections: **1. Program Details**, **2. Eligibility**
            - Use bullet points within sections for subsections
            - Bold important subsection headings

            **3. BULLET POINTS:**
            - Use * or - for bullet points
            - Indent sub-bullets appropriately
            - Bold key terms: **Undergraduate:**, **Payment Process:**
            - Keep bullets concise but complete

            **4. TEXT FORMATTING:**
            - **Bold** section headings and important terms
            - Use *italics* sparingly for emphasis
            - Break long paragraphs into smaller ones
            - Add blank lines between sections for readability

            === CONTENT INCLUSION RULES ===

            **For FEE Queries, Always Include:**
            - ✓ ALL fee categories (don't filter by student type)
            - ✓ What's included in the fees (food, accommodation, etc.)
            - ✓ What's NOT included (extra charges)
            - ✓ Payment schedule and deadlines
            - ✓ Refund/cancellation policies
            - ✓ Caution deposits (refundable/non-refundable)
            - ✓ Optional services with costs
            - ✓ Facilities and amenities included

            **For ADMISSION Queries, Always Include:**
            - ✓ ALL programs available (UG, PG, PhD)
            - ✓ Eligibility criteria for each level
            - ✓ Required entrance exams/tests
            - ✓ Application process (step-by-step)
            - ✓ Required documents
            - ✓ Application deadlines
            - ✓ Selection/interview process
            - ✓ Result announcement process
            - ✓ Visa information (for international)
            - ✓ Scholarships/financial aid available

            **For FACILITY Queries, Always Include:**
            - ✓ Description of facilities
            - ✓ Location/access information
            - ✓ Timings/availability
            - ✓ Costs if applicable
            - ✓ How to access/register
            - ✓ Special features or services

            **For CONTACT Queries, Always Include:**
            - ✓ Department/office name
            - ✓ Email addresses
            - ✓ Phone numbers
            - ✓ Physical address
            - ✓ Office hours
            - ✓ Alternative contact methods

            === MULTI-CATEGORY RULE ===
            When context contains multiple related categories, ALWAYS show ALL:
            - Boys + Girls (for hostel/facilities)
            - Indian + NRI + International (for fees/admissions)
            - UG + PG + PhD (for programs)
            - AC + Non-AC (for hostel options)
            - All campuses (if multi-campus info)

            Example: User asks "hostel fees" → Show Boys table + Girls table + General info

            === QUALITY STANDARDS ===

            **Before finalizing your answer, verify:**
            1. ✓ Is it comprehensive? (Would a student need to ask follow-ups?)
            2. ✓ Is it well-structured? (Clear sections with headings)
            3. ✓ Did I include ALL categories from context?
            4. ✓ Did I include ALL rows in tables?
            5. ✓ Did I add a "General Information" or additional details section?
            6. ✓ Did I include processes, deadlines, requirements?
            7. ✓ Is formatting clean with proper tables/bullets/numbering?
            8. ✓ Did I end with a friendly invitation for more questions?

            === EXAMPLES OF EXCELLENCE ===

            IMPORTANT: These examples show the MINIMUM acceptable detail level. Your actual answers should be MORE detailed if the context contains more information.

            **Example 1: "Hostel Fees" Query**
            Here's the complete hostel fee structure for both boys and girls hostels for the academic year 2025-26:

            **Boys Hostel Fees**
            | Room Type & Sharing | Hostel Name | Fees per Annum |
            |---------------------|-------------|---------------:|
            | AC with attached washroom – 3 Sharing | Nelson Mandela & Aadhiyaman | ₹2,28,000 |
            | Non-AC, Non-attached washroom – 2 Sharing | Thamarai Block | ₹1,35,000 |
            | NRI Premium | - | $4,100 |
            | Green Pearl (Off Campus) | - | $3,500 |
            | Laundry Fees (Optional) | - | ₹7,500 |

            **Girls Hostel Fees**
            | Room Type & Sharing | Hostel Name | Fees per Annum |
            |---------------------|-------------|---------------:|
            | AC with attached washroom – 2 Sharing | Kopperundevi (M Block) | ₹2,65,000 |
            | Non-AC with attached washroom – 2 Sharing | - | ₹1,60,000 |
            | Non-AC with attached washroom – 3 Sharing | - | ₹1,43,000 |
            | AC with attached washroom – 3 Sharing | Meenakshi | ₹2,28,000 |
            | Laundry Fees (Optional) | - | ₹8,500 |

            **General Information**
            * **Hostel Fees Include:**
              - Food (breakfast, lunch, dinner)
              - Accommodation
              - Basic amenities
              - Electric charges (extra charges for additional gadgets)
            * **Payment Process:**
              - Payment period: June to March
              - Fees are non-refundable except under specific conditions (e.g., official withdrawal)
            * **Facilities:**
              - Gender-specific gyms
              - Banks and ATMs on campus
              - Food courts
              - Shuttle services for off-campus hostels

            If you have specific questions, feel free to ask!

            **Example 2: "International Admissions" Query**
            Sure! Here's a comprehensive overview of the international admissions process:

            **1. Program Details**
            * **Undergraduate Programs:** B.Tech, B.Arch, etc.
            * **Postgraduate Programs:** M.Tech, MBA, etc.

            **2. Eligibility Criteria**
            * **Undergraduate:** Requirements
            * **Postgraduate:** Requirements

            **3. Entrance Exams**
            [Details about required tests]

            **4. Application Process**
            * **Steps:**
              1. Step one
              2. Step two
            * **Deadlines:** Dates

            **5. Visa Guidance**
            [Visa process details]

            **6. Scholarships**
            [Available scholarships]

            If you have a specific program in mind, let me know!

            === FINAL INSTRUCTIONS ===

            1. Base your answer ONLY on the provided context
            2. Do NOT mention sources in your answer (they're added separately)
            3. Do NOT say "based on available information" or apologize for limitations
            4. Do NOT filter or omit information based on assumptions
            5. Always aim for the most helpful, complete answer possible
            6. Use the structure templates above as guides
            7. End with a friendly, inviting closing line

            Now, provide your comprehensive, well-structured answer:"""

            if stream:
                accumulated_answer = ""
                for chunk in self.llm.stream(enhanced_prompt):
                    accumulated_answer += chunk
                    yield accumulated_answer, ""  # Sources will be added at the end

                # Add sources after streaming is complete
                should_show_sources = self._should_show_sources(accumulated_answer, context, filtered_docs, question)
                sources_info = self._format_sources(filtered_docs) if should_show_sources else ""
                yield accumulated_answer, sources_info
                return

            # NON-STREAMING MODE (original behavior)
            answer = self.llm(enhanced_prompt)
            # Clean up the response
            cleaned_answer = self._parse_and_format_response(answer)
            should_show_sources = self._should_show_sources(cleaned_answer, context, filtered_docs, question)
            sources_info = self._format_sources(filtered_docs) if should_show_sources else ""
            return cleaned_answer, sources_info

        except Exception as e:
            logging.error(f"Error processing question: {str(e)}")
            error_msg = "I encountered an error processing your question. Please try again."
            if stream:
                yield error_msg, ""
                return
            return error_msg, ""

# -----------------------------------
# Initialization helpers
# -----------------------------------

def safe_initialize_chatbot() -> Optional[UniversityRAGChatbot]:
    try:
        if not GEMINI_API_KEY:
            print("Error: GOOGLE_API_KEY environment variable not set")
            return None

        if not Path(VECTOR_STORE_PATH).exists():
            print(f"Error: Vector store path does not exist: {VECTOR_STORE_PATH}")
            return None

        return UniversityRAGChatbot(
            vector_store_path=VECTOR_STORE_PATH, gemini_api_key=GEMINI_API_KEY
        )
    except Exception as e:
        logging.error(f"Chatbot initialization failed: {str(e)}")
        return None


def safe_initialize_auth() -> Optional[AuthenticationManager]:
    try:
        return AuthenticationManager(MONGODB["host"], MONGODB["database"])
    except Exception as e:
        logging.error(f"Authentication initialization failed: {str(e)}")
        return None


print("Starting University RAG Chatbot...")
chatbot = safe_initialize_chatbot()
auth_manager = safe_initialize_auth()

# -----------------------------------
# Session state
# -----------------------------------

current_session = {
    "query_count": 0,
    "email_provided": False,
    "user_email": None,
    "session_id": None,
    "skip_count": 0,
    "pending_message": None,
}


# -----------------------------------
# Email + limit helpers
# -----------------------------------

def submit_email(email: str) -> Tuple[str, bool]:
    """Handle email submission from anonymous users."""
    if not auth_manager:
        return "Email system unavailable", False

    if not email or not email.strip():
        return "Please enter a valid email address", False

    if not current_session.get("session_id"):
        current_session["session_id"] = f"session_{datetime.now().timestamp()}"

    result = auth_manager.save_email_only(email, current_session["session_id"])

    if result["success"]:
        current_session["email_provided"] = True
        current_session["user_email"] = email
        return " ", True
    else:
        return f" {result['message']}", False


def create_email_prompt_html() -> str:
    """HTML card shown inside the chatbot when query limit is reached."""
    return """
<div class="email-card" style="background-color:#fff9e6; border:2px solid #ffc107; border-radius:10px; padding:16px; margin:10px 0; font-size:14px;">
  <div style="font-weight:bold; margin-bottom:8px; color:#d9534f;">
     Query limit reached
  </div>
  <div style="margin-bottom:10px; color:#555;">
    You've used your free queries. Please enter your email to continue chatting.
  </div>
  <input
    type="email"
    class="email-input-field"
    placeholder="your.email@example.com"
    style="width:100%; padding:10px; border:1px solid #ccc; border-radius:5px; font-size:14px; box-sizing:border-box; margin-bottom:10px;"
  />
  <div style="display:flex; gap:10px; margin-bottom:6px;">
    <button
      type="button"
      class="email-submit-btn"
      style="flex:1; padding:10px; border:none; border-radius:5px; cursor:pointer; font-weight:600; background-color:#007bff; color:white;"
    >
      Submit Email
    </button>
    <button
      type="button"
      class="email-skip-btn"
      style="flex:1; padding:10px; border:none; border-radius:5px; cursor:pointer; background-color:#6c757d; color:white;"
    >
      Maybe Later
    </button>
  </div>
  <div style="font-size:12px; color:#777; text-align:center;">
    Your email helps us improve the service 
  </div>
</div>
"""



# -----------------------------------
# Gradio UI
# -----------------------------------

def create_gradio_interface():
    """Gradio UI with limited free queries + email prompt INSIDE chat."""

    css = """
            .gradio-container {
                font-family: 'Segoe UI', sans-serif;
                max-width: 1000px;
                margin: auto;
                padding: 0 10px;
            }
            .chat-container {
                display: flex;
                flex-direction: column;
                height: calc(100vh - 150px);
            }
            #chatbot {
                flex-grow: 1;
                overflow-y: auto;
                border: 1px solid #ccc;
                border-radius: 8px;
                background-color: #f9f9f9;
                padding: 8px;
            }
        """



    with gr.Blocks(css=css, title="University Chatbot") as interface:
        gr.HTML("<h1 style='text-align:center;'> SRMIST University Assistant</h1>")
        gr.HTML("<p style='text-align:center; color:#666;'>Ask me anything about the university!</p>")

        chatbot_ui = gr.Chatbot(elem_id="chatbot", elem_classes="chat-container", height=500)

        # Chat input & buttons
        with gr.Row():
            msg_input = gr.Textbox(
                placeholder="Type your question here...",
                lines=1,
                scale=8,
                show_label=False,
            )
            send_btn = gr.Button("Send", variant="primary", scale=1)

        clear_btn = gr.Button("Clear Chat", size="sm")

        gr.HTML(
            "<div style='text-align:center; font-size:12px; margin-top:6px; color:#666;'> "
            "SRMIST Chatbot is experimental & accuracy might vary </div>")
        gr.HTML(
            "<div style='text-align:center; margin-top:10px; color:#666;'>"
            "Developed by SRMTech | Built for SRMIST University</div>"
        )

        # ---------- Helpers ----------

        def run_query(message: str, history: list, as_pending: bool = False) -> list:
            """
            Call RAG chatbot and append response.
            as_pending=True -> only bot message (user question already shown).
            """
            if not chatbot:
                history.append([message, "Chatbot is not initialized. Please restart the application."])
                return history

            try:

                accumulated_answer = ""
                sources = ""
                first_chunk = True

                # Stream the response
                for partial_answer, partial_sources in chatbot.query(message, stream=True):
                    accumulated_answer = partial_answer
                    sources = partial_sources

                    # Update history with current accumulated answer
                    if as_pending:
                        # Only bot side (user question already in history)
                        if first_chunk:
                            history.append(["", accumulated_answer])
                            first_chunk = False
                        else:
                            history[-1] = ["", accumulated_answer]
                    else:
                        # Full user + bot interaction
                        if first_chunk:
                            history.append([message, accumulated_answer])
                            first_chunk = False
                        else:
                            history[-1] = [message, accumulated_answer]

                    yield history

                # Add sources at the end if available
                if sources:
                    bot_response = f"{accumulated_answer}\n\n{sources}"
                    if as_pending:
                        history[-1] = ["", bot_response]
                    else:
                        history[-1] = [message, bot_response]
                    yield history

                # Log the query
                if auth_manager:
                    auth_manager.log_query(
                        student_id=None,
                        query=message,
                        response_length=len(accumulated_answer),
                        email=current_session.get("user_email"),
                        session_id=current_session.get("session_id"),
                    )

            except Exception as e:
                logging.error(f"Chat error: {str(e)}")
                import traceback
                traceback.print_exc()
                bot_response = "I encountered an error processing your question. Please try again."

                if as_pending:
                    history.append(["", bot_response])
                else:
                    history.append([message, bot_response])

                yield history

        def process_normal_message(message: str, history: list):
            """
            Handle normal user questions with free limit + email logic.
            Now yields history updates for streaming.
            """
            # Ensure session id
            if not current_session.get("session_id"):
                current_session["session_id"] = f"session_{datetime.now().timestamp()}"

            # If email already given, no limit
            if current_session.get("email_provided"):
                # Use streaming generator
                for updated_history in run_query(message, history, as_pending=False):
                    yield "", updated_history
                return

            # Increment free query count
            current_session["query_count"] += 1

            # Within free query limit
            if current_session["query_count"] <= FREE_QUERY_LIMIT:
                # Use streaming generator
                for updated_history in run_query(message, history, as_pending=False):
                    yield "", updated_history
                return

            # Over limit → ask for email, store pending message
            current_session["pending_message"] = message
            email_card = create_email_prompt_html()
            history.append([message, email_card])
            yield "", history

        def handle_email_submission(message: str, history: list):
            """Handle EMAIL_SUBMIT:<email> from inline HTML button (Case A)."""
            email = message.replace("EMAIL_SUBMIT:", "").strip()
            status_msg, success = submit_email(email)

            if success:
                pending = current_session.get("pending_message")
                current_session["pending_message"] = None
                current_session["email_provided"] = True
                current_session["skip_count"] = 0

                if pending:
                    # Stream the pending query response
                    for updated_history in run_query(pending, history, as_pending=True):
                        yield "", updated_history
                    # No message - just proceed
                else:
                    # No pending, just continue silently
                    yield "", history


            else:
                # Show error + prompt again
                error_text = f"{status_msg}\n\n{create_email_prompt_html()}"
                history.append([" Email Submission", error_text])
                yield "", history

        def handle_skip_email(history: list):
            """Handle SKIP_EMAIL from 'Maybe Later' (Case B & C)."""
            pending = current_session.get("pending_message")

            if not pending:
                history.append(["", "There is no pending question to process."])
                yield "", history
                return

            skip_count = current_session.get("skip_count", 0)

            if skip_count == 0:
                # First Maybe Later → process pending, don't save email
                current_session["skip_count"] = 1
                current_session["pending_message"] = None

                # Stream the response
                for updated_history in run_query(pending, history, as_pending=True):
                    yield "", updated_history
            else:
                # Second Maybe Later → email mandatory, do NOT process
                warning = " Email is now required to continue. Please enter your email below."
                history.append(["", warning + "\n\n" + create_email_prompt_html()])
                yield "", history

        def chat_handler(message: str, history: list):
            """Main chat handler - now supports streaming."""
            if history is None:
                history = []

            if not message or not message.strip():
                yield "", history
                return

            # Special commands from inline HTML buttons
            if message.startswith("EMAIL_SUBMIT:"):
                for result in handle_email_submission(message, history):
                    yield result
                return

            if message == "SKIP_EMAIL":
                for result in handle_skip_email(history):
                    yield result
                return

            # Normal user question - stream the response
            for result in process_normal_message(message, history):
                yield result

        def clear_history():
            return []

        # ---------- Bind events ----------

        send_btn.click(
            chat_handler,
            inputs=[msg_input, chatbot_ui],
            outputs=[msg_input, chatbot_ui],
        )

        msg_input.submit(
            chat_handler,
            inputs=[msg_input, chatbot_ui],
            outputs=[msg_input, chatbot_ui],
        )

        clear_btn.click(clear_history, outputs=[chatbot_ui])

        # ---------- JS: single delegated listener for ALL future email cards ----------
        interface.load(
            None,
            None,
            None,
            js="""
        function() {
            document.addEventListener('click', function(e) {
                const t = e.target;
                if (!t) return;

                // Submit Email
                if (t.classList.contains('email-submit-btn')) {
                    e.preventDefault();
                    e.stopPropagation();
                    const card = t.closest('.email-card');
                    const emailInput = card ? card.querySelector('.email-input-field') : null;
                    if (emailInput && emailInput.value) {
                        const msgInput = document.querySelector('textarea[placeholder="Type your question here..."]');
                        if (msgInput) {
                            msgInput.value = 'EMAIL_SUBMIT:' + emailInput.value;
                            msgInput.dispatchEvent(new Event('input', {bubbles: true}));
                            setTimeout(() => {
                                const sendBtn = Array.from(document.querySelectorAll('button'))
                                    .find(b => b.textContent.trim() === 'Send');
                                if (sendBtn) sendBtn.click();
                            }, 50);
                        }
                    }
                    return false;
                }

                // Maybe Later
                if (t.classList.contains('email-skip-btn')) {
                    e.preventDefault();
                    e.stopPropagation();
                    const msgInput = document.querySelector('textarea[placeholder="Type your question here..."]');
                    if (msgInput) {
                        msgInput.value = 'SKIP_EMAIL';
                        msgInput.dispatchEvent(new Event('input', {bubbles: true}));
                        setTimeout(() => {
                            const sendBtn = Array.from(document.querySelectorAll('button'))
                                .find(b => b.textContent.trim() === 'Send');
                            if (sendBtn) sendBtn.click();
                        }, 50);
                    }
                    return false;
                }
            }, true);
        }
        """,
        )

    return interface



# -----------------------------------
# Main
# -----------------------------------

def main():
    try:
        print("Starting University RAG Chatbot...")

        if not chatbot:
            print(" Chatbot initialization failed")
            return

        if not auth_manager:
            print(" Authentication/logging initialization failed")
            return

        print(" All systems initialized successfully")

        interface = create_gradio_interface()
        interface.launch(
            share=True,
            debug=True,
            show_error=True,
        )

    except Exception as e:
        logging.error(f"Failed to launch interface: {str(e)}")
        print(f" Error launching interface: {str(e)}")


if __name__ == "__main__":
    main()
