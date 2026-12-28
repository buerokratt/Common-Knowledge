const express = require("express");
const cors = require("cors");
const { Client } = require("@opensearch-project/opensearch");
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");

// Every endpoint except /health checks the caller's key first. A caller sends
// its key in this header, and a request passes only if it holds the key of a
// service allowed to call this one: the user-facing Ruuter or Ruuter-internal.
const SERVICE_KEY_HEADER = "x-ruuter-service-key";

// The keys come from the shared constants.ini, as for the other services, or
// from the environment, which overrides it. Docker mounts it at
// /app/constants.ini; locally it is read from the repository root. A later
// file overrides an earlier one.
function readConstants(files) {
  const values = {};
  for (const file of files) {
    let text;
    try {
      text = fs.readFileSync(file, "utf8");
    } catch {
      continue;
    }
    for (const raw of text.split(/\r?\n/)) {
      const line = raw.trim();
      const eq = line.indexOf("=");
      if (!line || line.startsWith("#") || eq < 0) continue;
      values[line.slice(0, eq).trim().toUpperCase()] = line
        .slice(eq + 1)
        .trim()
        .replace(/^["']|["']$/g, "");
    }
  }
  return values;
}

const constants = readConstants([
  path.join(__dirname, "..", "constants.ini"),
  path.join(__dirname, "constants.ini"),
]);
// Unset keys are dropped, so they let no one in. Never logged.
const allowedKeys = ["CKB_RUUTER_SERVICE_KEY", "CKB_RUUTER_INTERNAL_SERVICE_KEY"]
  .map((name) => process.env[name] ?? constants[name] ?? "")
  .filter((key) => key !== "")
  .map((key) => Buffer.from(key));

// A missing or empty header never matches, and neither does the literal
// "[#...]" text a Ruuter sends when its constants.ini does not define the key.
function isAllowedKey(sent) {
  if (!sent || sent.startsWith("[#")) return false;
  const sentBytes = Buffer.from(sent);
  return allowedKeys.some(
    (key) =>
      key.length === sentBytes.length && crypto.timingSafeEqual(key, sentBytes),
  );
}

function requireServiceKey(req, res, next) {
  if (req.path === "/health") return next();
  if (!isAllowedKey(req.get(SERVICE_KEY_HEADER))) {
    return res.status(401).json({ error: "unauthorized" });
  }
  return next();
}

const app = express();
app.use(cors());
app.use(requireServiceKey);
app.use(express.json({ limit: "10mb" })); // Support large bulk requests

console.log("🚀 Starting Search Service...");

// Configuration
const config = {
  opensearch: {
    node: process.env.OPENSEARCH_URL || "http://opensearch-node:9200",
  },
  dataPath: process.env.DATA_PATH || "/app/data",
};

console.log("📋 Configuration:", config);

// Initialize OpenSearch client. The login and CA are optional: a local
// OpenSearch without the security plugin needs neither.
const clientOptions = {
  node: config.opensearch.node,
  requestTimeout: 30000,
  pingTimeout: 10000,
};
if (process.env.OPENSEARCH_USERNAME) {
  clientOptions.auth = {
    username: process.env.OPENSEARCH_USERNAME,
    password: process.env.OPENSEARCH_PASSWORD || "",
  };
}
if (process.env.OPENSEARCH_CA_CERT) {
  clientOptions.ssl = { ca: fs.readFileSync(process.env.OPENSEARCH_CA_CERT) };
}
const opensearch = new Client(clientOptions);

// Test OpenSearch connection
async function testConnection() {
  try {
    const health = await opensearch.cluster.health();
    console.log("✅ OpenSearch connected:", health.body.status);
  } catch (error) {
    console.error("❌ OpenSearch connection failed:", error.message);
  }
}

// Create index for a source
async function createSourceIndex(sourceId) {
  const indexName = `source_${sourceId}`;

  try {
    const exists = await opensearch.indices.exists({ index: indexName });

    if (!exists.body) {
      const indexConfig = {
        index: indexName,
        body: {
          mappings: {
            properties: {
              source_file_id: { type: "keyword" },
              document_type: { type: "keyword" },
              page_title: { type: "text", analyzer: "standard" },
              file_name: { type: "text" },
              url: {
                type: "keyword",
                fields: {
                  text: { type: "text", analyzer: "standard" },
                },
              },
              subsector: { type: "keyword" },
              content: { type: "text", analyzer: "standard" },
              indexed_at: { type: "date" },
              file_size: { type: "integer" },
            },
          },
          settings: {
            number_of_shards: 1,
            number_of_replicas: 0,
          },
        },
      };

      await opensearch.indices.create(indexConfig);
      console.log(`✅ Created index: ${indexName}`);
    }

    return indexName;
  } catch (error) {
    console.error(`❌ Error creating index ${indexName}:`, error.message);
    throw error;
  }
}

// Read file content from volume
function readFileContent(filePath) {
  try {
    const fullPath = path.join(config.dataPath, filePath);

    if (!fs.existsSync(fullPath)) {
      console.warn(`⚠️  File not found: ${fullPath}`);
      return null;
    }

    const content = fs.readFileSync(fullPath, "utf8");
    return content;
  } catch (error) {
    console.error(`❌ Error reading file ${filePath}:`, error.message);
    return null;
  }
}

// Bulk index documents
app.post("/index/:sourceId/bulk", async (req, res) => {
  try {
    const { sourceId } = req.params;
    const { documents } = req.body;

    if (!documents || !Array.isArray(documents)) {
      return res.status(400).json({ error: "Documents array is required" });
    }

    console.log(
      `📦 Bulk indexing ${documents.length} documents for source: ${sourceId}`
    );

    // Create index if it doesn't exist
    const indexName = await createSourceIndex(sourceId);

    // Prepare bulk operations
    const bulkOperations = [];
    const results = {
      indexed: 0,
      failed: 0,
      errors: [],
    };

    for (const doc of documents) {
      try {
        // Read content from file
        const content = readFileContent(doc.content_path);

        if (!content) {
          results.failed++;
          results.errors.push(`Failed to read: ${doc.content_path}`);
          continue;
        }

        // Prepare document for indexing
        const document = {
          source_file_id: doc.source_file_id,
          document_type: doc.document_type,
          page_title: doc.page_title,
          file_name: doc.file_name,
          url: doc.url,
          subsector: doc.subsector,
          content: content,
          indexed_at: new Date().toISOString(),
          file_size: content.length,
        };

        // Add to bulk operations
        bulkOperations.push({
          index: {
            _index: indexName,
            _id: `${doc.source_file_id}_${doc.document_type}`,
          },
        });
        bulkOperations.push(document);
      } catch (error) {
        results.failed++;
        results.errors.push(
          `Error processing ${doc.source_file_id}: ${error.message}`
        );
      }
    }

    // Execute bulk operation
    if (bulkOperations.length > 0) {
      const bulkResponse = await opensearch.bulk({
        body: bulkOperations,
      });

      // Process results
      if (bulkResponse.body.errors) {
        bulkResponse.body.items.forEach((item, index) => {
          if (item.index?.error) {
            results.failed++;
            results.errors.push(`Bulk error: ${item.index.error.reason}`);
          } else {
            results.indexed++;
          }
        });
      } else {
        results.indexed = bulkOperations.length / 2; // Each doc has 2 operations
      }
    }

    console.log(
      `✅ Bulk indexing completed: ${results.indexed} indexed, ${results.failed} failed`
    );

    res.json({
      success: true,
      source_id: sourceId,
      results: results,
    });
  } catch (error) {
    console.error("❌ Bulk indexing error:", error.message);
    res
      .status(500)
      .json({ error: "Bulk indexing failed", details: error.message });
  }
});

// Search in source
app.get("/search/:sourceId", async (req, res) => {
  try {
    const { sourceId } = req.params;
    const { q = "", page = 1, size = 10, onlyIds = false } = req.query;

    const indexName = `source_${sourceId}`;

    // Check if index exists
    const exists = await opensearch.indices.exists({ index: indexName });
    if (!exists.body) {
      return res.json({
        results: [],
        sourceFileIds: [],
        total: 0,
        page: parseInt(page),
        size: parseInt(size),
        totalPages: 0,
      });
    }

    if (onlyIds === "true") {
      // For onlyIds, we need to paginate by unique source_file_ids

      // First, get all matching documents (no pagination yet)
      const allDocsQuery = {
        index: indexName,
        body: {
          size: 1000, // Get more docs to find unique source_file_ids
          query: {
            bool: {
              should: q.trim()
                ? [
                    {
                      term: {
                        url: {
                          value: q.trim(),
                          boost: 100,
                        },
                      },
                    },
                    {
                      multi_match: {
                        query: q.trim(),
                        fields: [
                          "url.text^5",
                          "content^3",
                          "page_title^2",
                          "file_name^2",
                        ],
                        type: "best_fields",
                      },
                    },
                  ]
                : [{ match_all: {} }],
              minimum_should_match: q.trim() ? 1 : 0,
            },
          },
          _source: ["source_file_id"],
          sort: ["_score"],
        },
      };

      const allDocsResponse = await opensearch.search(allDocsQuery);

      // Extract unique source_file_ids while preserving order
      const uniqueSourceFileIds = [];
      const seen = new Set();

      for (const hit of allDocsResponse.body.hits.hits) {
        const sourceFileId = hit._source.source_file_id;
        if (!seen.has(sourceFileId)) {
          seen.add(sourceFileId);
          uniqueSourceFileIds.push(sourceFileId);
        }
      }

      // Apply pagination to unique source_file_ids
      const totalUnique = uniqueSourceFileIds.length;
      const startIndex = (parseInt(page) - 1) * parseInt(size);
      const endIndex = startIndex + parseInt(size);
      const paginatedIds = uniqueSourceFileIds.slice(startIndex, endIndex);

      return res.json({
        sourceFileIds: paginatedIds,
        total: totalUnique,
        page: parseInt(page),
        size: parseInt(size),
        totalPages: Math.ceil(totalUnique / parseInt(size)),
      });
    } else {
      // For full results, return documents with pagination
      const searchQuery = {
        index: indexName,
        body: {
          from: (parseInt(page) - 1) * parseInt(size),
          size: parseInt(size),
          query: {
            bool: {
              should: q.trim()
                ? [
                    {
                      term: {
                        url: {
                          value: q.trim(),
                          boost: 100,
                        },
                      },
                    },
                    {
                      multi_match: {
                        query: q.trim(),
                        fields: [
                          "url.text^5",
                          "content^3",
                          "page_title^2",
                          "file_name^2",
                        ],
                        type: "best_fields",
                      },
                    },
                  ]
                : [{ match_all: {} }],
              minimum_should_match: q.trim() ? 1 : 0,
            },
          },
          highlight: {
            fields: {
              content: {
                fragment_size: 150,
                number_of_fragments: 3,
              },
            },
          },
          sort: ["_score"],
        },
      };

      const response = await opensearch.search(searchQuery);

      const results = response.body.hits.hits.map((hit) => ({
        id: hit._id,
        score: hit._score,
        source_file_id: hit._source.source_file_id,
        document_type: hit._source.document_type,
        page_title: hit._source.page_title,
        file_name: hit._source.file_name,
        url: hit._source.url,
        subsector: hit._source.subsector,
        indexed_at: hit._source.indexed_at,
        file_size: hit._source.file_size,
        content_preview: hit._source.content.substring(0, 200) + "...",
        highlights: hit.highlight || {},
      }));

      return res.json({
        results,
        total: response.body.hits.total.value,
        page: parseInt(page),
        size: parseInt(size),
        totalPages: Math.ceil(response.body.hits.total.value / parseInt(size)),
        query: q,
      });
    }
  } catch (error) {
    console.error("❌ Search error:", error.message);
    res.status(500).json({ error: "Search failed", details: error.message });
  }
});

// Get full document content
app.get("/document/:sourceId/:documentId", async (req, res) => {
  try {
    const { sourceId, documentId } = req.params;
    const indexName = `source_${sourceId}`;

    const response = await opensearch.get({
      index: indexName,
      id: documentId,
    });

    res.json({
      id: response.body._id,
      source: response.body._source,
    });
  } catch (error) {
    if (error.body?.found === false) {
      return res.status(404).json({ error: "Document not found" });
    }

    console.error("❌ Get document error:", error.message);
    res.status(500).json({ error: "Failed to retrieve document" });
  }
});

// Delete source index
app.delete("/index/:sourceId", async (req, res) => {
  try {
    const { sourceId } = req.params;
    const indexName = `source_${sourceId}`;

    const exists = await opensearch.indices.exists({ index: indexName });

    if (exists.body) {
      await opensearch.indices.delete({ index: indexName });
      console.log(`✅ Deleted index: ${indexName}`);
    }

    res.json({ success: true, message: `Index ${indexName} deleted` });
  } catch (error) {
    console.error(`❌ Error deleting index:`, error.message);
    res.status(500).json({ error: "Failed to delete index" });
  }
});

// Delete documents by source_file_id
app.delete("/documents/:sourceId/:sourceFileId", async (req, res) => {
  try {
    const { sourceId, sourceFileId } = req.params;
    const indexName = `source_${sourceId}`;

    // Check if index exists
    const exists = await opensearch.indices.exists({ index: indexName });
    if (!exists.body) {
      console.warn(`Index not found for source: ${sourceId}`);
      return res.json({
        success: true,
        source_id: sourceId,
        source_file_id: sourceFileId,
        deleted_count: 0,
        status: "index_not_found",
      });
    }

    console.log(
      `🗑️  Deleting documents with source_file_id: ${sourceFileId} from source: ${sourceId}`
    );

    // Use delete by query to remove all documents with the specified source_file_id
    const deleteResponse = await opensearch.deleteByQuery({
      index: indexName,
      body: {
        query: {
          term: {
            source_file_id: sourceFileId,
          },
        },
      },
    });

    const deletedCount = deleteResponse.body.deleted;

    console.log(
      `✅ Deleted ${deletedCount} documents with source_file_id: ${sourceFileId}`
    );

    res.json({
      success: true,
      source_id: sourceId,
      source_file_id: sourceFileId,
      deleted_count: deletedCount,
      took: deleteResponse.body.took,
    });
  } catch (error) {
    console.error("❌ Delete by source_file_id error:", error.message);
    res.status(500).json({
      error: "Failed to delete documents",
      details: error.message,
    });
  }
});

// Bulk delete documents by multiple source_file_ids
app.post("/documents/bulk-delete", async (req, res) => {
  try {
    // Support both array format and wrapped object format for Ruuter compatibility
    const deleteRequests = Array.isArray(req.body) ? req.body : (req.body.deletes || []);

    if (!Array.isArray(deleteRequests) || deleteRequests.length === 0) {
      return res.status(400).json({
        error: "Request body must be a non-empty array of delete requests",
      });
    }

    console.log(`🗑️  Bulk deleting ${deleteRequests.length} source files from search index`);

    const results = [];
    let totalDeleted = 0;

    // Group requests by source_id to minimize index lookups
    const groupedBySource = deleteRequests.reduce((acc, req) => {
      const { source_id, source_file_id } = req;
      if (!acc[source_id]) {
        acc[source_id] = [];
      }
      acc[source_id].push(source_file_id);
      return acc;
    }, {});

    // Process each source
    for (const [sourceId, sourceFileIds] of Object.entries(groupedBySource)) {
      const indexName = `source_${sourceId}`;

      // Check if index exists
      const exists = await opensearch.indices.exists({ index: indexName });
      if (!exists.body) {
        console.warn(`⚠️  Index not found for source: ${sourceId}`);
        results.push({
          source_id: sourceId,
          source_file_ids: sourceFileIds,
          deleted_count: 0,
          status: "index_not_found",
        });
        continue;
      }

      // Delete all documents for these source_file_ids
      const deleteResponse = await opensearch.deleteByQuery({
        index: indexName,
        body: {
          query: {
            terms: {
              source_file_id: sourceFileIds,
            },
          },
        },
      });

      const deletedCount = deleteResponse.body.deleted;
      totalDeleted += deletedCount;

      console.log(
        `✅ Deleted ${deletedCount} documents from source ${sourceId} (${sourceFileIds.length} files)`
      );

      results.push({
        source_id: sourceId,
        source_file_ids: sourceFileIds,
        deleted_count: deletedCount,
        status: "success",
      });
    }

    res.json({
      success: true,
      total_deleted: totalDeleted,
      total_files: deleteRequests.length,
      results: results,
    });
  } catch (error) {
    console.error("❌ Bulk delete error:", error.message);
    res.status(500).json({
      error: "Failed to bulk delete documents",
      details: error.message,
    });
  }
});

// Health check
app.get("/health", async (req, res) => {
  try {
    const health = await opensearch.cluster.health();
    res.json({
      status: "healthy",
      opensearch: health.body.status,
      timestamp: new Date().toISOString(),
    });
  } catch (error) {
    res.status(500).json({
      status: "unhealthy",
      error: error.message,
      timestamp: new Date().toISOString(),
    });
  }
});

// Get source statistics
app.get("/stats/:sourceId", async (req, res) => {
  try {
    const { sourceId } = req.params;
    const indexName = `source_${sourceId}`;

    const exists = await opensearch.indices.exists({ index: indexName });
    if (!exists.body) {
      return res.json({
        total_documents: 0,
        document_types: {},
        subsectors: {},
      });
    }

    const response = await opensearch.search({
      index: indexName,
      body: {
        size: 0,
        aggs: {
          document_types: {
            terms: { field: "document_type" },
          },
          subsectors: {
            terms: { field: "subsector" },
          },
        },
      },
    });

    res.json({
      total_documents: response.body.hits.total.value,
      document_types: response.body.aggregations.document_types.buckets,
      subsectors: response.body.aggregations.subsectors.buckets,
    });
  } catch (error) {
    console.error("❌ Stats error:", error.message);
    res.status(500).json({ error: "Failed to get statistics" });
  }
});

// Initialize and start server
async function start() {
  try {
    await testConnection();

    const PORT = process.env.PORT || 3000;
    app.listen(PORT, () => {
      console.log(`🔍 Search Service running on port ${PORT}`);
      console.log(`📁 Data path: ${config.dataPath}`);
    });
  } catch (error) {
    console.error("❌ Failed to start service:", error);
    process.exit(1);
  }
}

start();
