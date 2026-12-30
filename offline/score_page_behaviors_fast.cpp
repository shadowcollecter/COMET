#include <algorithm>
#include <charconv>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

constexpr char kMagic[8] = {'P', 'G', 'B', 'H', 'V', '0', '0', '1'};

struct PageStats
{
	uint64_t page_events = 0;
	uint64_t row_occurrences = 0;
	uint64_t distinct_rows = 0;
	uint64_t multirow_events = 0;
	uint64_t cofetch_rows = 0;
	uint64_t reuse_events = 0;
	uint64_t recent_reuse_events = 0;
	uint64_t singleton_recent_reuse_events = 0;
	uint64_t reuse_distance_sum = 0;
	uint64_t last_seen_batch = 0;
	bool seen = false;
};

template <typename T>
T parse_unsigned(std::string_view text, const char* field)
{
	T value = 0;
	auto result = std::from_chars(text.data(), text.data() + text.size(), value);
	if (result.ec != std::errc() || result.ptr != text.data() + text.size()) {
		throw std::runtime_error(std::string("invalid ") + field);
	}
	return value;
}

template <typename T>
std::vector<T> read_binary_vector(const std::filesystem::path& path)
{
	std::ifstream input(path, std::ios::binary | std::ios::ate);
	if (!input) {
		throw std::runtime_error("cannot open " + path.string());
	}
	auto size = input.tellg();
	if (size < 0 || static_cast<uint64_t>(size) % sizeof(T) != 0) {
		throw std::runtime_error("invalid binary vector size: " + path.string());
	}
	std::vector<T> values(static_cast<size_t>(size) / sizeof(T));
	input.seekg(0);
	input.read(reinterpret_cast<char*>(values.data()), size);
	if (!input) {
		throw std::runtime_error("cannot read " + path.string());
	}
	return values;
}

template <typename T>
void write_value(std::ofstream& output, T value)
{
	output.write(reinterpret_cast<const char*>(&value), sizeof(value));
}

class Scanner
{
public:
	Scanner(std::vector<uint32_t> page_by_vertex,
		std::vector<uint64_t> table_offsets,
		uint64_t total_pages,
		uint64_t recent_reuse_window)
		: page_by_vertex_(std::move(page_by_vertex)),
		  table_offsets_(std::move(table_offsets)),
		  stats_(total_pages),
		  recent_reuse_window_(recent_reuse_window)
	{
		if (table_offsets_.size() < 2 || table_offsets_.front() != 0 ||
			table_offsets_.back() != page_by_vertex_.size()) {
			throw std::runtime_error("table offsets do not cover page map");
		}
		for (size_t i = 1; i < table_offsets_.size(); ++i) {
			if (table_offsets_[i] < table_offsets_[i - 1]) {
				throw std::runtime_error("table offsets are not monotonic");
			}
		}
		for (uint32_t page : page_by_vertex_) {
			if (page >= total_pages) {
				throw std::runtime_error("page map exceeds total_pages");
			}
		}
	}

	void scan(const std::filesystem::path& trace)
	{
		std::ifstream input(trace);
		if (!input) {
			throw std::runtime_error("cannot open trace " + trace.string());
		}
		std::string line;
		if (!std::getline(input, line)) {
			throw std::runtime_error("trace is empty");
		}
		strip_cr(line);
		if (line != "batch_id,table_id,phase,num_indices,indices") {
			throw std::runtime_error("unsupported trace header");
		}

		uint64_t row_number = 1;
		while (std::getline(input, line)) {
			++row_number;
			strip_cr(line);
			if (line.empty()) {
				throw std::runtime_error("empty trace row " + std::to_string(row_number));
			}
			parse_row(line, row_number);
		}
		flush_batch();
	}

	void write(const std::filesystem::path& output_path) const
	{
		auto temporary = output_path;
		temporary += ".tmp";
		std::ofstream output(temporary, std::ios::binary | std::ios::trunc);
		if (!output) {
			throw std::runtime_error("cannot open output " + temporary.string());
		}
		output.write(kMagic, sizeof(kMagic));
		write_value<uint64_t>(output, stats_.size());
		uint64_t observed = 0;
		for (const auto& stats : stats_) {
			observed += stats.seen ? 1 : 0;
		}
		write_value<uint64_t>(output, observed);
		for (uint64_t page_id = 0; page_id < stats_.size(); ++page_id) {
			const auto& stats = stats_[page_id];
			if (!stats.seen) {
				continue;
			}
			write_value<uint32_t>(output, static_cast<uint32_t>(page_id));
			write_value<uint64_t>(output, stats.page_events);
			write_value<uint64_t>(output, stats.row_occurrences);
			write_value<uint64_t>(output, stats.distinct_rows);
			write_value<uint64_t>(output, stats.multirow_events);
			write_value<uint64_t>(output, stats.cofetch_rows);
			write_value<uint64_t>(output, stats.reuse_events);
			write_value<uint64_t>(output, stats.recent_reuse_events);
			write_value<uint64_t>(output, stats.singleton_recent_reuse_events);
			write_value<uint64_t>(output, stats.reuse_distance_sum);
		}
		output.close();
		if (!output) {
			throw std::runtime_error("cannot write output " + temporary.string());
		}
		std::filesystem::rename(temporary, output_path);
	}

private:
	static void strip_cr(std::string& value)
	{
		if (!value.empty() && value.back() == '\r') {
			value.pop_back();
		}
	}

	void parse_row(const std::string& line, uint64_t row_number)
	{
		size_t comma[4];
		size_t position = 0;
		for (size_t i = 0; i < 4; ++i) {
			comma[i] = line.find(',', position);
			if (comma[i] == std::string::npos) {
				throw std::runtime_error("malformed trace row " + std::to_string(row_number));
			}
			position = comma[i] + 1;
		}
		if (line.find(',', position) != std::string::npos) {
			throw std::runtime_error("unexpected comma in trace row " + std::to_string(row_number));
		}

		const uint64_t batch = parse_unsigned<uint64_t>(
			std::string_view(line).substr(0, comma[0]), "batch_id");
		const uint64_t table = parse_unsigned<uint64_t>(
			std::string_view(line).substr(comma[0] + 1, comma[1] - comma[0] - 1),
			"table_id");
		const std::string_view phase = std::string_view(line).substr(
			comma[1] + 1, comma[2] - comma[1] - 1);
		if (phase != "forward") {
			return;
		}
		const uint64_t declared = parse_unsigned<uint64_t>(
			std::string_view(line).substr(comma[2] + 1, comma[3] - comma[2] - 1),
			"num_indices");
		if (table + 1 >= table_offsets_.size()) {
			throw std::runtime_error("table_id outside table offsets at row " +
				std::to_string(row_number));
		}

		if (!have_batch_) {
			current_batch_ = batch;
			have_batch_ = true;
		} else if (batch != current_batch_) {
			if (batch < current_batch_) {
				throw std::runtime_error("batch order decreased at row " +
					std::to_string(row_number));
			}
			flush_batch();
			current_batch_ = batch;
		}

		const std::string_view indices = std::string_view(line).substr(comma[3] + 1);
		uint64_t parsed = 0;
		size_t start = 0;
		while (start < indices.size()) {
			size_t end = indices.find(';', start);
			if (end == std::string_view::npos) {
				end = indices.size();
			}
			if (end == start) {
				throw std::runtime_error("empty feature ID at row " +
					std::to_string(row_number));
			}
			const uint64_t feature = parse_unsigned<uint64_t>(
				indices.substr(start, end - start), "feature_id");
			const uint64_t row_count = table_offsets_[table + 1] - table_offsets_[table];
			if (feature >= row_count) {
				throw std::runtime_error("feature ID outside table at row " +
					std::to_string(row_number));
			}
			const uint64_t vertex = table_offsets_[table] + feature;
			const uint64_t page = page_by_vertex_[vertex];
			batch_rows_.push_back((page << 32) | vertex);
			++parsed;
			start = end + 1;
		}
		if (parsed != declared) {
			throw std::runtime_error("num_indices mismatch at row " +
				std::to_string(row_number));
		}
	}

	void flush_batch()
	{
		if (!have_batch_) {
			return;
		}
		std::sort(batch_rows_.begin(), batch_rows_.end());
		size_t cursor = 0;
		while (cursor < batch_rows_.size()) {
			const uint32_t page = static_cast<uint32_t>(batch_rows_[cursor] >> 32);
			size_t page_end = cursor;
			uint64_t distinct = 0;
			uint64_t previous_vertex = std::numeric_limits<uint64_t>::max();
			while (page_end < batch_rows_.size() &&
				static_cast<uint32_t>(batch_rows_[page_end] >> 32) == page) {
				const uint64_t vertex = batch_rows_[page_end] & 0xFFFFFFFFULL;
				if (vertex != previous_vertex) {
					++distinct;
					previous_vertex = vertex;
				}
				++page_end;
			}
			auto& stats = stats_[page];
			stats.page_events += 1;
			stats.row_occurrences += page_end - cursor;
			stats.distinct_rows += distinct;
			stats.multirow_events += distinct >= 2 ? 1 : 0;
			stats.cofetch_rows += distinct > 0 ? distinct - 1 : 0;
			const bool singleton = distinct == 1;
			if (stats.seen) {
				const uint64_t distance = current_batch_ - stats.last_seen_batch;
				stats.reuse_events += 1;
				stats.reuse_distance_sum += distance;
				if (distance <= recent_reuse_window_) {
					stats.recent_reuse_events += 1;
					stats.singleton_recent_reuse_events += singleton ? 1 : 0;
				}
			}
			stats.last_seen_batch = current_batch_;
			stats.seen = true;
			cursor = page_end;
		}
		batch_rows_.clear();
	}

	std::vector<uint32_t> page_by_vertex_;
	std::vector<uint64_t> table_offsets_;
	std::vector<PageStats> stats_;
	uint64_t recent_reuse_window_;
	bool have_batch_ = false;
	uint64_t current_batch_ = 0;
	std::vector<uint64_t> batch_rows_;
};

}

int main(int argc, char** argv)
{
	if (argc != 6) {
		std::cerr << "usage: score_page_behaviors_fast TRACE PAGE_MAP OFFSETS "
			"TOTAL_PAGES OUTPUT\n";
		return 2;
	}
	try {
		const auto page_map = read_binary_vector<uint32_t>(argv[2]);
		const auto offsets = read_binary_vector<uint64_t>(argv[3]);
		const auto total_pages = parse_unsigned<uint64_t>(argv[4], "total_pages");
		const auto recent_window = 256;
		Scanner scanner(page_map, offsets, total_pages, recent_window);
		scanner.scan(argv[1]);
		scanner.write(argv[5]);
	} catch (const std::exception& error) {
		std::cerr << "score_page_behaviors_fast: " << error.what() << '\n';
		return 2;
	}
	return 0;
}
